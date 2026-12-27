########################################################################################################
#                                                                                                      #
#  OpenATVstatus: shows current build status of images and estimates time to next image build          #
#  Coded by Mr.Servo @ OpenATV (c) 2023-2026                                                           #
#  ----------------------------------------------------------------------------------------------------#
#  This plugin is licensed under the GNU version 3.0 <https://www.gnu.org/licenses/gpl-3.0.en.html>.   #
#  This plugin is NOT free software. It is open source, you are allowed to modify it (if you keep      #
#  the license), but it may not be commercially distributed. Advertise with this tool is not allowed.  #
#  For other uses, permission from the authors is necessary.                                           #
#                                                                                                      #
########################################################################################################

# PYTHON IMPORTS
from datetime import datetime, timedelta
from json import loads
from re import search
from shutil import rmtree
from os.path import exists, join
from tempfile import mkdtemp
from zoneinfo import ZoneInfo
from requests import get
from requests.exceptions import RequestException
from twisted.internet.reactor import callFromThread, callInThread

# ENIGMA IMPORTS
from enigma import BT_HALIGN_CENTER, BT_KEEP_ASPECT_RATIO, BT_SCALE, BT_VALIGN_CENTER, eTimer, getPeerStreamingBoxes
from Components.ActionMap import ActionMap
from Components.config import ConfigSelection, ConfigSubsection, ConfigText, config
from Components.Label import Label
from Components.Pixmap import Pixmap
from Components.SystemInfo import BoxInfo
from Components.Sources.List import List
from Screens.MessageBox import MessageBox
from Screens.Screen import Screen
from Screens.Setup import Setup
from Tools.Directories import SCOPE_PLUGINS, resolveFilename
from Tools.LoadPixmap import LoadPixmap

# PLUGIN IMPORTS
from . import _, __version__  # for localized messages
from .buildstatus import BuildStatus

# PLUGIN GLOBALS
BS = BuildStatus()
BS.start()

helplist = [x.split(" ")[0] for x in BS.archlist]
archlist = []
for arch in helplist:
	archparts = arch.split("_")
	version = _("oldest available version") if archparts[1] == "oldest" else _("latest available version")
	archlist.append((arch, f"{archparts[0].upper()} ({version})"))
archlist = sorted(archlist)
datechoices = [("%d.%m.%Y", "dd.mm.yyyy"), ("%d/%m/%Y", "dd/mm/yyyy"), ("%d-%m-%Y", "dd-mm-yyyy"), ("%Y/%m/%d", "yyyy/mm/dd"),
				("%Y-%d-%m", "yyyy-mm-dd"), ("%-d.%-m.%Y", "d.m.yyyy"), ("%-m/%-d/%Y", "m/d/yyyy"), ("%Y/%-m/%-d", "yyyy/m/d")]
config.plugins.OpenATVstatus = ConfigSubsection()
config.plugins.OpenATVstatus.animate = ConfigSelection(default="50", choices=[("0", _("off")), ("70", _("slower")), ("50", _("normal")), ("30", _("faster"))])
config.plugins.OpenATVstatus.favarch = ConfigSelection(default="current", choices=[("current", _("selected box"))] + archlist)
config.plugins.OpenATVstatus.nextbuild = ConfigSelection(default="relative", choices=[("relative", _("relative time")), ("absolute", _("absolute time"))])
config.plugins.OpenATVstatus.timezone = ConfigSelection(default="local", choices=[("local", _("local time (this box)")), ("server", _("server time (UTC)"))])
config.plugins.OpenATVstatus.dateformat = ConfigSelection(default="%d.%m.%Y", choices=datechoices)
config.plugins.OpenATVstatus.favboxes = ConfigText(default="", fixed_size=False)


class ATVGlobals:
	VERSION = f"v{__version__}"
	MODULE_NAME = __name__.split(".")[-2]
	FAV_LIST = [tuple(x.strip() for x in item.replace("(", "").replace(")", "").split(",")) for item in config.plugins.OpenATVstatus.favboxes.value.split(";")] if config.plugins.OpenATVstatus.favboxes.value else []
	PIC_URL = "https://raw.githubusercontent.com/oe-alliance/remotes/master/boxes/"
	TEMP_PATH = mkdtemp(prefix="OpenATVstatus-")
	PLACE_HOLDER = "{iconspath}/"
	ICONS_PATH = resolveFilename(SCOPE_PLUGINS, "Extensions/OpenATVstatus/icons")
	NO_SERVER_TEXT = "no server"
	NO_SERVER_FOUND_TEXT = "no server found"
	NO_SERVER_STATUS = ("unclear", NO_SERVER_TEXT, NO_SERVER_TEXT, NO_SERVER_FOUND_TEXT, NO_SERVER_FOUND_TEXT, NO_SERVER_FOUND_TEXT)


atvglobals = ATVGlobals


class ATVHelpers:
	def format_datetime(self, datetime_str):
		if datetime_str:
			if datetime_str != "00:00:00":
				berlin = datetime.strptime(datetime_str, "%Y/%m/%d, %H:%M:%S").replace(tzinfo=ZoneInfo("Europe/Berlin"))  # server time
				utc = berlin.astimezone(ZoneInfo("UTC"))  # UTC time as a uniform basis
				time = utc.astimezone() if config.plugins.OpenATVstatus.timezone.value == "local" else utc  # local time on user demand
				time_format = f"{config.plugins.OpenATVstatus.dateformat.value} %H:%M h"
				return f"{time.strftime(time_format)}"
			else:
				datetime_str = ""
		return datetime_str

	def round_minutes(self, time_str):
		if time_str:
			time_str = time_str.split(",")  # handle those exceptions: e.g. '-1 day, 23:59:24'
			time_list = time_str[0].strip().split(":") if len(time_str) == 1 else time_str[1].strip().split(":")
			time_str = f"{int(timedelta(hours=int(time_list[0]), minutes=int(time_list[1]), seconds=(int(time_list[2]) + 30) // 60 * 60).total_seconds() / 60)} min"
		return time_str

	def get_architecture_with_fallback(self, requested_arch):
		"""Find a platform for the requested architecture with intelligent fallback."""
		if not requested_arch or not BS.platlist:
			return BS.platlist[0] if BS.platlist else None
		# Try the requested architecture first
		platform = BS.getplatform(requested_arch)
		if platform:
			return platform
		# If not found, try intelligent fallback based on architecture
		arch_parts = requested_arch.split("_")
		base_arch = arch_parts[0].upper() if len(arch_parts) > 0 else ""
		# Try same architecture with _latest
		if base_arch:
			fallback_arch = f"{base_arch}_latest"
			platform = BS.getplatform(fallback_arch)
			if platform:
				return platform
		# Try fallback priority list: ARM_latest → MIPSEL_latest → DEVEL_latest
		for fallback in ["ARM_latest", "MIPSEL_latest", "DEVEL_latest"]:
			platform = BS.getplatform(fallback)
			if platform:
				return platform
		# Last resort: return first available
		return BS.platlist[0] if BS.platlist else None


class Carousel:
	def __init__(self, delay=50):
		self.delay = delay
		self.error = None
		self.stepcount = 0
		self.forward = True
		self.carousel_timer = None
		self.callactive = False
		self.prevstr = ""
		self.currstr = ""
		self.nextstr = ""
		self.carousel_timer = eTimer()
		self.carousel_timer.callback.append(self.turn)

	def start(self, choice_list, index, callback):
		if not choice_list:
			self.error = f"[{atvglobals.MODULE_NAME}] ERROR in module 'start': choicelist is empty or None!"
			return
		self.choicelist = choice_list
		self.callback = callback
		self.build_rotate_list()
		self.move_to_index(index)
		self.prevstr = self.rlist[0]
		self.currstr = self.rlist[1]
		self.nextstr = self.rlist[2]
		self.maxlen = max([len(item) for item in self.rlist])

	def stop(self):
		self.callback = None
		self.set_standby()

	def set_standby(self):
		self.callactive = False
		if self.carousel_timer:
			self.carousel_timer.stop()

	def set_delay(self, delay=50):
		self.delay = delay

	def build_rotate_list(self):
		self.rlist = self.choicelist * max(1, 4 - len(self.choicelist))  # fill-up tiny rlists only

	def move_to_index(self, index):
		index = index % len(self.choicelist)
		self.build_rotate_list()
		if index == 0:
			self.rlist = self.rlist[-1:] + self.rlist[:-1]  # rotate backward
		elif index > 1:
			self.rlist = self.rlist[index - 1:] + self.rlist[:index - 1]  # rotate forward to desired position

	def turn_forward(self):  # pre-calculated constants to improve performance of 'self.turn'
		self.forward = True
		self.prevold = self.rlist[0]
		self.currold = self.rlist[1]
		self.nextold = self.rlist[2]
		self.rlist = self.rlist[1:] + self.rlist[:1]  # rotate forward
		self.prevnew = self.rlist[0]
		self.currnew = self.rlist[1]
		self.nextnew = self.rlist[2]
		self.set_timer()

	def turn_backward(self):  # pre-calculated constants to improve performance of 'self.turn'
		self.forward = False
		self.prevnew = self.rlist[0]
		self.currnew = self.rlist[1]
		self.nextnew = self.rlist[2]
		self.rlist = self.rlist[-1:] + self.rlist[:-1]  # rotate backward
		self.prevold = self.rlist[0]
		self.currold = self.rlist[1]
		self.nextold = self.rlist[2]
		self.set_timer()

	def set_timer(self):
		if self.carousel_timer:
			self.stepcount = 0
			self.callactive = True
			self.carousel_timer.start(self.delay, False)

	def turn(self):  # rotates letters
		self.stepcount += 1
		step = self.stepcount if self.forward else -self.stepcount
		self.prevstr = f"{self.prevold[step:]}{self.prevnew[:step]}"
		self.currstr = f"{self.currold[step:]}{self.currnew[:step]}"
		self.nextstr = f"{self.nextold[step:]}{self.nextnew[:step]}"
		if abs(step) > self.maxlen:
			self.set_standby()
		if self.callactive and self.callback:
			self.callback((self.prevstr, self.currstr, self.nextstr))


class ATVFavorites(Screen, ATVHelpers):
	skin = """
		<screen name="ATVFavorites" position="center,center" size="820,653" resolution="1280,720" title="" flags="wfNoBorder">
			<ePixmap position="10,10" size="300,50" pixmap="{iconspath}/openATV.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="version" position="290,40" size="40,20" font="Regular;16" halign="left" valign="center" />
			<widget source="Title" render="Label" position="410,16" size="330,48" font="Regular;36" halign="left" valign="bottom" />
			<widget source="global.CurrentTime" render="Label" position="680,10" size="140,60" font="Regular;50" noWrap="1" halign="center" valign="bottom" foregroundColor="#00FFFFFF" backgroundColor="#1A0F0F0F" transparent="1">
				<convert type="ClockToText">Default</convert>
			</widget>
			<widget source="global.CurrentTime" render="Label" position="520,10" size="160,26" font="Regular;16" noWrap="1" halign="right" valign="bottom" foregroundColor="#00FFFFFF" backgroundColor="#1A0F0F0F" transparent="1">
				<convert type="ClockToText">Format:%A</convert>
			</widget>
			<widget source="global.CurrentTime" render="Label" position="520,34" size="160,26" font="Regular;16" noWrap="1" halign="right" valign="bottom" foregroundColor="#00FFFFFF" backgroundColor="#1A0F0F0F" transparent="1">
				<convert type="ClockToText">Format:%e. %B</convert>
			</widget>
			<widget source="menu" render="Listbox" position="10,70" size="800,500" enableWrapAround="1" scrollbarMode="showOnDemand">
				<convert type="TemplatedMultiContent">
					{"templates":
						{"default": (100, [
							MultiContentEntryRectangle(pos=(0,0), size=(800,1), borderWidth=1, borderColor=0x00C5C5C5, borderColorSelected=0x00C5C5C5), # line separator
							MultiContentEntryPixmapAlphaTest(pos=(14,10), size=(166,42), png=9, flags=BT_SCALE),
							MultiContentEntryText(text="BuildStatus:", pos=(200,6), size=(130,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(text="BuildTime:", pos=(200,36), size=(130,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(text="BoxesAhead:", pos=(200,66), size=(130,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(text="StartBuild:", pos=(440,6), size=(110,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(text="EndBuild:", pos=(440,36), size=(110,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(text="NextBuild:", pos=(440,66), size=(110,26), font=0, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER),
							MultiContentEntryText(pos=(14,50), size=(166,26), font=1, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_CENTER|RT_VALIGN_CENTER, text=0),
							MultiContentEntryText(pos=(14,70), size=(166,26), font=2, color=0x20B0B0B0, color_sel=0x20B0B0B0, flags=RT_HALIGN_CENTER|RT_VALIGN_CENTER, text=1),
							MultiContentEntryText(pos=(330,6), size=(110,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=2),
							MultiContentEntryText(pos=(330,36), size=(110,26), font=0, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=3),
							MultiContentEntryText(pos=(330,66), size=(110,26), font=0, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=4),
							MultiContentEntryText(pos=(550,6), size=(210,26), font=0, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=5),
							MultiContentEntryText(pos=(550,36), size=(210,26), font=0, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=6),
							MultiContentEntryText(pos=(550,66), size=(210,26), font=0, color=0x20FFFFFF, color_sel=0x20FFFFFF, flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=7),
							MultiContentEntryPixmapAlphaTest(pos=(760,20), size=(24,60), png=10, flags=BT_SCALE)
							]),
							"emptylist": (220, [
							MultiContentEntryText(pos=(10,143), size=(773,40), font=2, flags=RT_HALIGN_CENTER|RT_VALIGN_CENTER, text=0),
							MultiContentEntryText(pos=(10,183), size=(773,40), font=2, flags=RT_HALIGN_CENTER|RT_VALIGN_CENTER, color=0x20F47D19, color_sel=0x2020F47D19, text=1)
							],False)
						},
					"fonts": [gFont("Regular",21), gFont("Regular",18), gFont("Regular",16)],
					"itemHeight":100
					}
				</convert>
			</widget>
			<eLabel position="10,570" size="780,28" backgroundColor="grey" zPosition="-1" />
			<widget name="platinfo" position="16,570" size="793,28" font="Regular;20" halign="center" valign="center" foregroundColor="black" backgroundColor="grey" />
			<widget name="red" position="33,610" size="6,43" backgroundColor="red" zPosition="1" />
			<ePixmap position="314,616" size="30,30" pixmap="{iconspath}/key_ok.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<ePixmap position="494,616" size="30,30" pixmap="{iconspath}/key_info.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<ePixmap position="660,616" size="30,30" pixmap="{iconspath}/key_menu.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="key_red" position="50,616" size="300,28" font="Regular;20" foregroundColor="grey" />
			<widget name="key_ok" position="350,616" size="370,28" font="Regular;20" foregroundColor="grey" />
			<widget name="key_info" position="530,616" size="120,28" font="Regular;20" halign="left" foregroundColor="grey" />
			<widget name="key_menu" position="696,616" size="170,28" font="Regular;20" halign="left" foregroundColor="grey" />
		</screen>"""

	def __init__(self, session):
		self.session = session
		self.skin = self.skin.replace(atvglobals.PLACE_HOLDER, atvglobals.ICONS_PATH)
		Screen.__init__(self, session)
		self.setTitle(_("Favorites"))
		self.boxlist = []
		self.foundFavs = []
		self.platdict = {}
		self.currindex = 0
		self["version"] = Label(atvglobals.VERSION)
		self["platinfo"] = Label()
		self["red"] = Label("")
		self["key_red"] = Label(_("remove box from favorites"))
		self["key_ok"] = Label(_("Images list"))
		self["key_info"] = Label(_("Boxdetails"))
		self["key_menu"] = Label(_("Settings"))
		self["menu"] = List([])
		self["actions"] = ActionMap(["WizardActions",
									"DirectionActions",
									"MenuActions",
									"ColorActions"], {
										"ok": self.key_ok,
										"back": self.exit,
										"cancel": self.exit,
										"red": self.key_red,
										"blue": self.key_ok,
										"up": self.key_up,
										"down": self.key_down,
										"right": self.key_pagedown,
										"left": self.key_pageup,
										"nextBouquet": self.key_pagedown,
										"prevBouquet": self.key_pageup,
										"info": self.key_info,
										"menu": self.open_config
									}, -1
							)
		self.onLayoutFinish.append(self.on_layout_finished)
		try:
			if not exists(atvglobals.TEMP_PATH):
				atvglobals.TEMP_PATH = mkdtemp(prefix="OpenATVstatus-")
		except OSError as error:
			self.session.open(MessageBox, f"Dateipfad für Boxbilder konnte nicht neu angelegt werden:\n'{error}'", type=MessageBox.TYPE_INFO, timeout=2, close_on_any_key=True)

	def on_layout_finished(self):
		callInThread(self.create_menu_list)

	def create_menu_list(self):
		box_list = []
		base_list = []
		box_pic_list = []
		status_list = []
		self.currindex = 0
		self["menu"].setList([])
		if atvglobals.FAV_LIST and BS.platlist:
			self["menu"].style = "default"
			used_archs = []
			for favorite in atvglobals.FAV_LIST:
				curr_fav = favorite[1]
				if curr_fav not in used_archs:
					used_archs.append(curr_fav)
			menu_list = []
			for curr_arch in used_archs:
				# for compatibility reasons: use oldest available platform if architecture version-no. is missing (older plugin releases)
				curr_plat = [plat for plat in BS.platlist if curr_arch.split(" ")[0].upper() in plat][0] if len(curr_arch.split(" ")) == 1 else curr_arch
				html_dict = BS.getbuildinfos(curr_plat)
				box_pix = None
				text_list = ["no box", "no platform", *atvglobals.NO_SERVER_STATUS, 0xFF0400, None]
				if html_dict:  # favorites' platform found
					for box in [item for item in atvglobals.FAV_LIST if item[1] in {item[1]}]:
						if box[1] in curr_arch and box[0] in html_dict["boxinfo"]:
							box_list.append((box[0], curr_arch))
							bd = html_dict["boxinfo"][box[0]]
							palette = {"Building": 0x00B028, "Failed": 0xFF0400, "Complete": 0xFFFFFF, "Waiting": 0xFFAE00}
							color = palette.get(bd["BuildStatus"], 0xB0B0B0)
							next_build, boxes_ahead, cycle_time, counter, failed = BS.evaluate(box[0], html_dict)
							if box[1] not in self.platdict:
								self.platdict[curr_plat] = {}
								self.platdict[curr_plat]["cycletime"] = f"{BS.strf_delta(cycle_time)[:5]} h"
								self.platdict[curr_plat]["boxcounter"] = f"{counter}"
								self.platdict[curr_plat]["boxfailed"] = f"{failed}"
							if BS.findbuildbox(html_dict):
								next_build = (
									self.format_datetime((datetime.now(tz=ZoneInfo("Europe/Berlin")) + next_build).strftime("%Y/%m/%d, %H:%M:%S"))
									if config.plugins.OpenATVstatus.nextbuild.value == "absolute" and next_build
									else f"{BS.strf_delta(next_build)[:5]} h"
								)
							else:
								next_build, boxes_ahead = "server paused", "unclear"
							build_time = self.round_minutes(bd["BuildTime"].strip())
							status_list.append(box)  # collect all server status (avoids flickering in menu)
							text_list = [box[0], box[1], bd["BuildStatus"], build_time, f"{boxes_ahead}", self.format_datetime(bd["StartBuild"]), self.format_datetime(bd["EndBuild"]), next_build, color, None]
							base_list.append(text_list)
							box_pix = self.image_display(box)
							if not box_pix:
								box_pic_list.append(box[0])  # collect missing box pictures (avoids flickering in menu)
				else:  # favorites' platform not found
					for box in atvglobals.FAV_LIST:
						if box[1] == curr_arch:
							box_list.append((box[0], curr_arch))
							text_list = [box[0], box[1], *atvglobals.NO_SERVER_STATUS, 0xFF0400, None]
							base_list.append(text_list)
							box_pix = self.image_display(box)
							if not box_pix:
								box_pic_list.append(box[0])  # collect missing box pictures (avoids flickering in menu)
				menu_list.append(text_list[:-1] + [box_pix] + [None])  # remove last entry 'serverstatus' from textlist (no need for skin)
			self["menu"].updateList(menu_list)
			self["red"].show()
			self["key_red"].show()
			self.baselist = base_list
			self.boxlist = box_list
			for box in status_list:  # download missing server status
				callInThread(self.get_server_status, box)
			for box_name in box_pic_list:  # download missing box pictures
				callInThread(self.img_download, box_name)
		else:
			self["red"].hide()
			self["key_red"].hide()
			self["menu"].style = "emptylist"
			self["menu"].updateList([(_("No favorites (box, platform) set yet."), _("Please select favorite(s) in the image lists."))])
		self["menu"].setIndex(self.currindex)
		self.update_status()

	def img_download(self, box_name):
		try:
			response = get(f"{atvglobals.PIC_URL}{box_name}.png".encode(), timeout=(3.05, 6))
			response.raise_for_status()
		except RequestException as error:
			print(f"[{atvglobals.MODULE_NAME}] ERROR in module 'img_download': {error}")
		else:
			if exists(atvglobals.TEMP_PATH):
				with open(join(atvglobals.TEMP_PATH, f"{box_name}.png"), "wb") as f:
					f.write(response.content)
		self.update_menu_list()

	def image_display(self, box):
		pic_file = join(atvglobals.TEMP_PATH, f"{box[0]}.png")
		return LoadPixmap(cached=True, path=pic_file) if exists(pic_file) else None

	def update_menu_list(self):
		menu_list = []
		for text_list in self.baselist:
			pic_file = join(atvglobals.TEMP_PATH, f"{text_list[0]}.png")
			box_pix = LoadPixmap(cached=True, path=pic_file) if exists(pic_file) else None
			pic_file = join(atvglobals.ICONS_PATH, text_list[9]) if text_list[9] else None
			status_pix = LoadPixmap(cached=True, path=pic_file) if pic_file and exists(pic_file) else None
			menu_list.append(tuple(text_list[:-1] + [box_pix] + [status_pix]))  # remove last entry 'serverstatus' from textlist (no need for skin)
		self["menu"].updateList(menu_list)

	def get_server_status(self, box):
		box = list(box)
		if box[0]:
			url = f"https://ampel.mynonpublic.com/status/index.php?boxname={box[0]}"
			try:
				response = get(url.encode(), timeout=(3.05, 6))
				response.raise_for_status()
			except RequestException as error:
				print(f"[{atvglobals.MODULE_NAME}] ERROR in module 'get_server_status': {error}")
			else:
				try:
					html_data = response.content.decode()
					if html_data:
						server = search(r"src='(.*?)'/></center>", html_data)
						if server:
							for idx in range(len(self.baselist)):
								if box == self.baselist[idx][:2]:
									self.baselist[idx][9] = server.group(1)  # replace last entry 'serverstatus'
									self.update_menu_list()
					self.error = f"[{atvglobals.MODULE_NAME}] ERROR in module 'getstatus': server access failed."
				except Exception as err:
					self.error = f"[{atvglobals.MODULE_NAME}] ERROR in module 'getstatus': invalid data from server {err}"
		else:
			self.error = f"[{atvglobals.MODULE_NAME}] ERROR in module 'getstatus': missing boxname"

	def update_status(self):
		if atvglobals.FAV_LIST:
			self.currindex = self["menu"].getSelectedIndex()
			if self.boxlist and self.currindex is not None:
				curr_plat = self.boxlist[self.currindex][1]
				if curr_plat in self.platdict.keys():
					plat_dict = self.platdict[curr_plat]
					self["platinfo"].setText(f"{_('platform')}: {curr_plat}, {_('last build cycle')}: {plat_dict['cycletime']}, {plat_dict['boxcounter']} {_('boxes')}, {_('failed')}: {plat_dict['boxfailed']}")
				else:
					self["platinfo"].setText(f"{_('platform')}: {_('invalid')}, {_('last build cycle')}: {_('unclear')}, {_('unclear')} {_('boxes')}, {_('failed')}: {_('unclear')}")

	def msgbox_cb(self, answer):
		if answer is True and self.boxlist and self.currindex is not None:
			atvglobals.FAV_LIST.remove(self.foundFavs[0])
			config.plugins.OpenATVstatus.favboxes.value = ";".join(f"({','.join(item)})" for item in atvglobals.FAV_LIST) if atvglobals.FAV_LIST else ""
			config.plugins.OpenATVstatus.favboxes.save()
			removed_box = self.boxlist[self.currindex]
			self.create_menu_list()
			self.session.open(MessageBox, text=_("Box '%s-%s' was sucessfully removed from favorites!") % removed_box, type=MessageBox.TYPE_INFO, timeout=2, close_on_any_key=True)

	def key_ok(self):
		if config.plugins.OpenATVstatus.favarch.value == "current":
			if self.boxlist and self.currindex is not None:
				curr_box = self.boxlist[self.currindex]
			elif BS.platlist:
				curr_box = ("", BS.platlist[0])
			else:
				return
		else:
			# Get the selected favorite box
			if self.boxlist and self.currindex is not None:
				box_name = self.boxlist[self.currindex][0]
				fav_arch = self.boxlist[self.currindex][1]  # Use the favorite's original architecture
			else:
				return
			# Try the favorite's original architecture first, then fallback
			platform = BS.getplatform(fav_arch)
			if platform is None:
				platform = self.get_architecture_with_fallback(fav_arch)
			curr_box = (box_name, platform) if platform else None
		self.oldfavlist = atvglobals.FAV_LIST[:]
		if curr_box and curr_box[1] in BS.platlist:
			self.session.openWithCallback(self.atv_images_list_cb, ATVImagesList, curr_box)

	def key_info(self):
		if self.boxlist and self.currindex is not None:
			curr_box = self.boxlist[self.currindex]
			if curr_box:
				self.session.open(ATVBoxDetails, curr_box)

	def key_red(self):
		if self.boxlist and self.currindex is not None:
			self.foundFavs = [item for item in atvglobals.FAV_LIST if item == self.boxlist[self.currindex]]
			if self.foundFavs:
				self.session.openWithCallback(self.msgbox_cb, MessageBox, _("Do you really want to remove Box '%s-%s' from favorites?") % self.boxlist[self.currindex], MessageBox.TYPE_YESNO, timeout=20, default=False)

	def atv_images_list_cb(self):
		if self.oldfavlist != atvglobals.FAV_LIST:  # any changes when running 'ATVImagesList'?
			self.create_menu_list()

	def key_up(self):
		self["menu"].up()
		self.update_status()

	def key_down(self):
		self["menu"].down()
		self.update_status()

	def key_pageup(self):
		self["menu"].pageUp()
		self.update_status()

	def key_pagedown(self):
		self["menu"].pageDown()
		self.update_status()

	def key_top(self):
		self["menu"].top()
		self.update_status()

	def key_bottom(self):
		self["menu"].bottom()
		self.update_status()

	def exit(self):
		BS.stop()
		if exists(atvglobals.TEMP_PATH):
			rmtree(atvglobals.TEMP_PATH)
		self.close()

	def open_config(self):
		self.session.openWithCallback(self.open_onfig_cb, ATVConfig)

	def open_onfig_cb(self):
			self.create_menu_list()


class ATVImagesList(Screen, ATVHelpers):
	skin = """
		<screen name="ATVImagesList" position="center,center" size="1240,690" resolution="1280,720" title="" flags="wfNoBorder">
			<ePixmap position="10,10" size="300,50" pixmap="{iconspath}/openATV.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="version" position="290,40" size="40,20" font="Regular;16" halign="left" valign="center" />
			<widget source="Title" render="Label" position="360,16" size="170,48" font="Regular;36" halign="left" valign="bottom" />
			<widget name="prev_label" position="530,10" size="170,24" font="Regular;16" halign="right" valign="top" />
			<widget name="curr_label" position="723,10" size="280,24" font="Regular;16" halign="center" valign="top" />
			<widget name="next_label" position="1030,10" size="170,24" font="Regular;16" halign="left" valign="top" />
			<ePixmap position="713,33" size="30,30" pixmap="{iconspath}/key_left.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<ePixmap position="986,33" size="30,30" pixmap="{iconspath}/key_right.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="prev_plat" position="530,26" size="170,36" font="Regular;24" halign="right" valign="bottom" />
			<widget name="curr_plat" position="723,20" size="280,50" font="Regular;33" halign="center" valign="bottom" foregroundColor="green" />
			<widget name="next_plat" position="1030,26" size="170,36" font="Regular;24" halign="left" valign="bottom" />
			<ePixmap position="1193,33" size="30,30" pixmap="{iconspath}/bouquet.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="curr_date" position="1100,6" size="120,30" font="Regular;20" halign="right" valign="top" />
			<eLabel position="10,70" size="1220,30" backgroundColor="grey" zPosition="-1" />
			<eLabel text="Nr" position="10,70" size="35,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="BoxName" position="55,70" size="190,30" font="Regular;20" halign="left" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="BuildStatus" position="200,70" size="110,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="StartBuild" position="310,70" size="230,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="StartFeedSync" position="540,70" size="230,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="EndBuild" position="770,70" size="230,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="SyncTime" position="1000,70" size="100,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel text="BuildTime" position="1110,70" size="100,30" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<widget source="menu" render="Listbox" position="10,100" size="1220,494" scrollbarMode="showOnDemand">
				<convert type="TemplatedMultiContent">
					{"template": [
					MultiContentEntryText(pos=(0,0), size=(35,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=0),
					MultiContentEntryText(pos=(45,0), size=(190,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_LEFT|RT_VALIGN_CENTER, text=1),
					MultiContentEntryText(pos=(190,0), size=(110,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=2),
					MultiContentEntryText(pos=(300,0), size=(230,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=3),
					MultiContentEntryText(pos=(530,0), size=(230,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=4),
					MultiContentEntryText(pos=(760,0), size=(230,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=5),
					MultiContentEntryText(pos=(990,0), size=(100,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=6),
					MultiContentEntryText(pos=(1100,0), size=(100,26), font=0, color=MultiContentTemplateColor(8), color_sel=MultiContentTemplateColor(8), flags=RT_HALIGN_RIGHT|RT_VALIGN_CENTER, text=7),
					],
					"fonts": [gFont("Regular",20), gFont("Regular",12)],
					"itemHeight":26
					}
				</convert>
			</widget>
			<eLabel position="10,594" size="1220,30" backgroundColor="grey" zPosition="-1" />
			<widget name="boxinfo" position="15,594" size="570,28" font="Regular;20" halign="left" valign="center" foregroundColor="black" backgroundColor="grey" />
			<widget name="platinfo" position="585,594" size="640,28" font="Regular;20" halign="right" valign="center" foregroundColor="black" backgroundColor="grey" />
			<eLabel name="red" position="36,643" size="6,43" backgroundColor="red" zPosition="1" />
			<eLabel name="green" position="316,643" size="6,43" backgroundColor="green" zPosition="1" />
			<eLabel name="yellow" position="596,643" size="6,43" backgroundColor="yellow" zPosition="1" />
			<ePixmap position="873,650" size="30,30" pixmap="{iconspath}/key_ok.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<ePixmap position="1060,650" size="30,30" pixmap="{iconspath}/key_menu.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="key_red" position="50,650" size="280,28" font="Regular;20" halign="left" foregroundColor="grey" />
			<widget name="key_green" position="330,650" size="300,28" font="Regular;20" halign="left" foregroundColor="grey" />
			<widget name="key_yellow" position="610,650" size="280,28" font="Regular;20" halign="left" foregroundColor="grey" />
			<widget name="key_ok" position="910,650" size="166,28" font="Regular;20" halign="left" foregroundColor="grey" />
			<widget name="key_menu" position="1096,650" size="250,28" font="Regular;20" halign="left" foregroundColor="grey" />
		</screen>"""

	def __init__(self, session, box):
		self.session = session
		self.currbox = box
		self.currplat = box[1]
		self.skin = self.skin.replace(atvglobals.PLACE_HOLDER, atvglobals.ICONS_PATH)
		Screen.__init__(self, session)
		self.setTitle(_("Images list"))
		self.boxlist = []
		self.htmldict = {}
		self.request_id = 0
		self.platidx = BS.platlist.index(self.currplat)
		self.currindex = 0
		self.favindex = 0
		self.foundFavs = []
		self["prev_plat"] = Label()
		self["curr_plat"] = Label()
		self["next_plat"] = Label()
		self["prev_label"] = Label()
		self["curr_label"] = Label()
		self["next_label"] = Label()
		self["version"] = Label(atvglobals.VERSION)
		self["curr_date"] = Label(datetime.now().strftime("%x"))
		self["boxinfo"] = Label()
		self["platinfo"] = Label()
		self["menu"] = List([])
		self["key_red"] = Label()
		self["key_green"] = Label(_("jump to construction site"))
		self["key_yellow"] = Label(_("jump to favorite(s)"))
		self["key_ok"] = Label(_("Boxdetails"))
		self["key_menu"] = Label(_("Settings"))
		self["actions"] = ActionMap(["WizardActions",
									"DirectionActions",
									"MenuActions",
									"ChannelSelectBaseActions",
									"ColorActions"], {
										"ok": self.key_ok,
										"back": self.exit,
										"cancel": self.exit,
										"red": self.key_red,
										"green": self.key_green,
										"yellow": self.key_yellow,
										"up": self.key_up,
										"down": self.key_down,
										"right": self.key_pagedown,
										"left": self.key_pageup,
										"nextBouquet": self.key_pageup,
										"prevBouquet": self.key_pagedown,
										"nextMarker": self.next_platform,
										"prevMarker": self.prev_platform,
										"info": self.key_ok,
										"menu": self.open_config
										}, -1
							)
		delay = int(config.plugins.OpenATVstatus.animate.value)
		self.CS = Carousel(delay if delay else 50)
		self.CS.start(BS.platlist, self.platidx, self.carousel_cb)
		self.onLayoutFinish.append(self.on_layout_finished)

	def on_layout_finished(self):
		self["prev_label"].setText(_("previous"))
		self["curr_label"].setText(_("current platform"))
		self["next_label"].setText(_("next"))
		self["menu"].setList([])
		self.set_platform_static()
		self.refresh_platlist()

	def refresh_platlist(self):
		self.currplat = BS.platlist[self.platidx]
		self.request_id += 1
		request_id = self.request_id
		self.htmldict = None
		self.make_imagelist()
		# Keep overlapping requests separate and apply results on the GUI thread.
		build_status = BuildStatus()
		build_status.platlist = BS.platlist
		build_status.platdict = BS.platdict
		build_status.getbuildinfos(self.currplat, callback=lambda build_info: callFromThread(self.refresh_cb, build_info, request_id))

	def refresh_cb(self, html_dict, request_id=None):
		if request_id is not None and request_id != self.request_id:
			return
		self.htmldict = html_dict  # for updateList in case config will be changed
		self.make_imagelist()

	def make_imagelist(self):
		menu_list = []
		box_list = []
		if self.htmldict:
			for box_name in self.htmldict["boxinfo"]:
				box_list.append((box_name, self.currplat))
				bd = self.htmldict["boxinfo"][box_name]
				palette = {"Building": 0x00B028, "Failed": 0xFF0400, "Complete": 0xB0B0B0, "Waiting": 0xFFAE00}
				color = 0xFDFf00 if [item for item in atvglobals.FAV_LIST if item == (box_name, self.currplat)] else palette.get(bd["BuildStatus"], 0xB0B0B0)
				build_time = self.round_minutes(bd["BuildTime"].strip())
				sync_time = self.round_minutes(bd["SyncTime"].strip())
				menu_list.append((bd["No"], box_name, bd["BuildStatus"], self.format_datetime(bd["StartBuild"]), self.format_datetime(bd["StartFeedSync"]), self.format_datetime(bd["EndBuild"]), sync_time, build_time, color))
		self.boxlist = box_list
		self["menu"].updateList(menu_list)
		if self.currbox and self.htmldict is not None:
			found_box = [item for item in box_list if item == self.currbox]
			if found_box:
				self["menu"].setIndex(self.boxlist.index(found_box[0]))
			self.currbox = None
		self.update_status()

	def update_status(self):
		self.currindex = self["menu"].getSelectedIndex()
		build_info = self.htmldict
		if build_info and self.currindex is not None and 0 <= self.currindex < len(self.boxlist):
			if self.boxlist[self.currindex] in atvglobals.FAV_LIST:
				self["key_red"].setText(_("remove box from favorites"))
			else:
				self["key_red"].setText(_("add box to favorites"))
			curr_box = self.boxlist[self.currindex][0]
			next_build, boxes_ahead, cycle_time, counter, failed = BS.evaluate(curr_box, build_info)
			build_status = build_info["boxinfo"][curr_box]["BuildStatus"]
			if next_build and BS.findbuildbox(build_info):
				box_info = _("Next build ends in %s, still %s boxes ahead") % (f"{BS.strf_delta(next_build)[:5]} h", boxes_ahead)
			elif build_status == "Building":
				box_info = _("Image is under construction, the duration is unclear...")
			elif build_status == "Waiting":
				box_info = _("Image is waiting with priority, the duration is unclear...")
			else:
				box_info = _("Server paused, unclear how many boxes are ahead...")
			self["boxinfo"].setText(box_info)
			if cycle_time:
				cycle_time = f"{BS.strf_delta(cycle_time)[:5]} h"
				self["platinfo"].setText(f"{_('last build cycle')}: {cycle_time}, {counter} {_('boxes')}, {_('failed')}: {failed}")
			else:
				self["platinfo"].setText(_("Nothing to do - no build cycle"))
		else:
			self.currindex = None
			self["key_red"].setText("")
			self["boxinfo"].setText(_("No box found in this platform!"))
			self["platinfo"].setText("")

	def next_platform(self):
		self.platidx = (self.platidx + 1) % len(BS.platlist)
		delay = int(config.plugins.OpenATVstatus.animate.value)
		if delay:
			self.CS.set_delay(delay)  # in case it has changed
			self.CS.turn_forward()
		else:
			self.set_platform_static()
		self.refresh_platlist()

	def prev_platform(self):
		self.platidx = (self.platidx - 1) % len(BS.platlist)
		delay = int(config.plugins.OpenATVstatus.animate.value)
		if delay:
			self.CS.set_delay(delay)  # in case it has changed
			self.CS.turn_backward()
		else:
			self.set_platform_static()
		self.refresh_platlist()

	def set_platform_static(self):
		self["prev_plat"].setText(BS.platlist[self.platidx - 1] if self.platidx > 0 else BS.platlist[len(BS.platlist) - 1])
		self["curr_plat"].setText(BS.platlist[self.platidx])
		self["next_plat"].setText(BS.platlist[self.platidx + 1] if self.platidx < len(BS.platlist) - 1 else BS.platlist[0])

	def carousel_cb(self, rotated):
		self["prev_plat"].setText(rotated[0])
		self["curr_plat"].setText(rotated[1])
		self["next_plat"].setText(rotated[2])

	def key_ok(self):
		if self.boxlist and self.currindex is not None:
			curr_box = self.boxlist[self.currindex]
			if curr_box:
				self.session.open(ATVBoxDetails, curr_box)

	def msgbox_cb(self, answer):
		if answer is True and self.boxlist and self.currindex is not None:
			atvglobals.FAV_LIST.remove(self.foundFavs[0])
			config.plugins.OpenATVstatus.favboxes.value = ";".join(f"({','.join(item)})" for item in atvglobals.FAV_LIST) if atvglobals.FAV_LIST else ""
			config.plugins.OpenATVstatus.favboxes.save()
			self.session.open(MessageBox, text=_("Box '%s-%s' was sucessfully removed from favorites!") % self.boxlist[self.currindex], type=MessageBox.TYPE_INFO, timeout=2, close_on_any_key=True)
			self.refresh_platlist()

	def key_red(self):
		if self.boxlist and self.currindex is not None:
			self.foundFavs = [item for item in atvglobals.FAV_LIST if item == self.boxlist[self.currindex]]
			if self.foundFavs:
				self.session.openWithCallback(self.msgbox_cb, MessageBox, _("Do you really want to remove Box '%s-%s' from favorites?") % self.boxlist[self.currindex], MessageBox.TYPE_YESNO, timeout=20, default=False)
			else:
				atvglobals.FAV_LIST.append(self.boxlist[self.currindex])
				config.plugins.OpenATVstatus.favboxes.value = ";".join(f"({','.join(item)})" for item in atvglobals.FAV_LIST) if atvglobals.FAV_LIST else ""
				config.plugins.OpenATVstatus.favboxes.save()
				self.session.open(MessageBox, text=_("Box '%s-%s' was sucessfully added to favorites!") % self.boxlist[self.currindex], type=MessageBox.TYPE_INFO, timeout=2, close_on_any_key=True)
				self.refresh_platlist()

	def key_green(self):
		if self.boxlist:
			find_build_box = (BS.findbuildbox(self.htmldict), self.currplat)
			if find_build_box in self.boxlist:
				self["menu"].setIndex(self.boxlist.index(find_build_box))
				self.update_status()
			else:
				self.session.open(MessageBox, text=_("At the moment no image is built on the platform '%s'!") % self.currplat, type=MessageBox.TYPE_INFO, timeout=5, close_on_any_key=True)

	def key_yellow(self):
		if self.boxlist and atvglobals.FAV_LIST:
			for offset in range(1, len(atvglobals.FAV_LIST) + 1):
				favorite_index = (self.favindex + offset) % len(atvglobals.FAV_LIST)
				favorite = atvglobals.FAV_LIST[favorite_index]
				if len(favorite) != 2 or not favorite[0] or not favorite[1]:
					continue
				platform = favorite[1] if " " in favorite[1] else BS.getplatform(favorite[1])
				if platform not in BS.platlist:
					continue
				favorite = (favorite[0], platform)
				if platform == self.currplat and favorite not in self.boxlist:
					continue
				self.favindex = favorite_index
				self.currbox = favorite
				if self.currbox in self.boxlist:
					self["menu"].setIndex(self.boxlist.index(self.currbox))
					self.update_status()
				else:
					self.platidx = BS.platlist.index(platform)
					self.CS.move_to_index(self.platidx)
					self.set_platform_static()
					self.refresh_platlist()
				break

	def key_up(self):
		self["menu"].up()
		self.update_status()

	def key_down(self):
		self["menu"].down()
		self.update_status()

	def key_pageup(self):
		self["menu"].pageUp()
		self.update_status()

	def key_pagedown(self):
		self["menu"].pageDown()
		self.update_status()

	def key_top(self):
		self["menu"].top()
		self.update_status()

	def key_bottom(self):
		self["menu"].bottom()
		self.update_status()

	def exit(self):
		self.request_id += 1  # Discard pending responses after the screen closes.
		self.CS.stop()
		self.close()

	def open_config(self):
		self.session.openWithCallback(self.open_onfig_cb, ATVConfig)

	def open_onfig_cb(self):
		self.make_imagelist()


class ATVBoxDetails(Screen):
	skin = """
		<screen name="ATVBoxDetails" position="center,center" size="666,486" resolution="1280,720" title="" flags="wfNoBorder">
			<ePixmap position="10,10" size="300,50" pixmap="{iconspath}/openATV.png" alphatest="blend" scaleFlags="1"  zPosition="1" />
			<widget name="version" position="290,40" size="40,20" font="Regular;16" halign="left" valign="center" />
			<widget source="Title" position="330,16" size="330,48" font="Regular;36" halign="left" valign="bottom" render="Label" />
			<widget name="curr_date" position="536,6" size="120,26" font="Regular;20" halign="right" valign="top" />
			<eLabel position="536,36" size="120,28" backgroundColor="grey" zPosition="-1" />
			<widget name="status" position="553,33" size="103,26" font="Regular;20" halign="center" valign="center" foregroundColor="black" backgroundColor="grey" />
			<widget name="picture" position="10,70" size="646,234" alphatest="blend" scaleFlags="1"  />
			<widget name="details" position="20,306" size="626,132" font="Regular;20" halign="left" valign="top" />
			<eLabel name="red" position="36,446" size="6,43" backgroundColor="red" zPosition="1" />
			<widget name="key_red" position="50,453" size="253,28" font="Regular;20" halign="left" foregroundColor="grey" />
		</screen>"""

	def __init__(self, session, box):
		self.session = session
		self.box = box
		self.skin = self.skin.replace(atvglobals.PLACE_HOLDER, atvglobals.ICONS_PATH)
		Screen.__init__(self, session)
		self.setTitle(_("Boxdetails"))
		self["version"] = Label(atvglobals.VERSION)
		self["curr_date"] = Label(datetime.now().strftime("%x"))
		self["status"] = Label()
		self["picture"] = Pixmap()
		self["details"] = Label()
		self["key_red"] = Label(_("Cancel"))
		self["actions"] = ActionMap(["OkCancelActions", "ColorActions"], {
								"ok": self.exit,
								"back": self.exit,
								"cancel": self.exit,
								"red": self.exit,
								}, -1
							)
		self.onLayoutFinish.append(self.on_layout_finished)

	def on_layout_finished(self):
		self["picture"].hide()
		self.picfile = join(atvglobals.TEMP_PATH, f"{self.box[0]}.png")
		if exists(self.picfile):
			self.img_download_cb()
		else:
			callInThread(self.img_download, self.box[0])
		status = "offline"
		details = ""
		if self.box[0] == BoxInfo.getItem("BoxName"):
			status = "online"
			details += f"{_('Model')}:\t{BoxInfo.getItem('displaymodel')}\n"
			details += f"{_('Brand')}:\t{BoxInfo.getItem('displaybrand')}\n"
			details += f"{_('Image')}:\t{BoxInfo.getItem('displaydistro')}\n"
			details += f"{_('Version')}:\t{BoxInfo.getItem('imageversion')}.{BoxInfo.getItem('imgrevision')}\n"
			details += f"{_('Chipset')}:\t{BoxInfo.getItem('socfamily')}\n"
			self["details"].setText(details)
		else:
			stream_urls = getPeerStreamingBoxes()
			if stream_urls:
				stream_url = [x for x in stream_urls if self.box[0] in x]  # example streamurls: ['http://gbue4k.local:8001', 'http://sf8008.local:8001']
				bd = self.get_api_data(f"{stream_url[0][:stream_url[0].rfind(':')]}:80/api/about") if stream_url else None
				if bd and bd["info"]:
					status = "online"
					details += f"{_('Model')}:\t{bd.get('info', {}).get('model', '')}\n"
					details += f"{_('Brand')}:\t{bd.get('info', {}).get('brand', '')}\n"
					details += f"{_('Image')}:\t{bd.get('info', {}).get('friendlyimagedistro', '')}\n"
					details += f"{_('Version')}:\t{bd.get('info', {}).get('imagever', '')}\n"
					details += f"{_("Chipset")}:\t{bd.get("info", {}).get("chipset", "")}h\n"
					self["status"].setText("online")
		if not details:
			details += f"{_('Model')}:\t{self.box[0]}\n"
			details += f"\n{_('Box is OFFLINE! No current details available')}"
		self["status"].setText(status)
		self["details"].setText(details)

	def get_api_data(self, api_url):
		try:
			response = get(api_url, timeout=(3.05, 6))
			response.raise_for_status()
			return loads(response.content)
		except RequestException as error:
			print(f"[{atvglobals.MODULE_NAME}] ERROR in module 'get_api_data': {error}")

	def img_download(self, box_name):
		try:
			response = get(f"{atvglobals.PIC_URL}{box_name}.png".encode(), timeout=(3.05, 6))
			response.raise_for_status()
		except RequestException as error:
			print(f"[{atvglobals.MODULE_NAME}] ERROR in module 'img_download': {error}")
		else:
			with open(join(atvglobals.TEMP_PATH, f"{box_name}.png"), "wb") as f:
				f.write(response.content)
		self.img_download_cb()

	def img_download_cb(self):
		self["picture"].instance.setPixmapScaleFlags(BT_SCALE | BT_KEEP_ASPECT_RATIO | BT_HALIGN_CENTER | BT_VALIGN_CENTER)
		self["picture"].instance.setPixmapFromFile(self.picfile)
		self["picture"].show()

	def exit(self):
		self.close()


class ATVConfig(Setup):
	def __init__(self, session):
		Setup.__init__(self, session, "OpenATVstatus", plugin="Extensions/OpenATVstatus", PluginLanguageDomain="OpenATVstatus")
