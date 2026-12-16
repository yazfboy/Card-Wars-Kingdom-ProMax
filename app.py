import hmac
import hashlib
import base64
import gzip
import hashlib
from io import BytesIO
import json
import random
import re
import shutil
import secrets
import string
import subprocess
import schedule
import threading
import time
from flask import Flask, Request, render_template, make_response, jsonify, request, redirect, abort, send_from_directory
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_bcrypt import Bcrypt
from werkzeug.middleware.proxy_fix import ProxyFix
import os
import argparse
from urllib.parse import parse_qs
from datetime import datetime, timedelta, timezone
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql import func
import discord_webhook

parser = argparse.ArgumentParser()
parser.add_argument('--host', type=str, default=os.environ.get('HOST', '0.0.0.0'))
parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', 5000)))
parser.add_argument('--debug', action='store_true')

args, _ = parser.parse_known_args()

app = Flask(__name__)

class NormalizeSlashesMiddleware:
	def __init__(self, wsgi_app):
		self.wsgi_app = wsgi_app

	def __call__(self, environ, start_response):
		path = environ.get("PATH_INFO", "")
		if "//" in path:
			environ["PATH_INFO"] = re.sub(r"/+", "/", path)
		return self.wsgi_app(environ, start_response)

app.wsgi_app = NormalizeSlashesMiddleware(ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1))

# Secret key: prefer FLASK_SECRET_KEY env var, fallback to local flaskkey file
if os.environ.get("FLASK_SECRET_KEY"):
	app.secret_key = os.environ["FLASK_SECRET_KEY"]
else:
	if not os.path.exists("flaskkey"):
		print("Creating new Flask secret key", flush=True)
		with open("flaskkey", "w") as f:
			f.write(''.join(random.choice(string.ascii_letters + string.digits) for i in range(50)))
	with open("flaskkey", "r") as f:
		app.secret_key = f.read().strip()

bcrypt = Bcrypt(app)

login_manager = LoginManager(app)
login_manager.login_view = '/admin'


class Base(DeclarativeBase):
  pass

database_url = os.environ.get("DATABASE_URL", "sqlite:///cardwarskingdom.db")
if database_url.startswith("postgres://"):
	database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://"):
	database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
db = SQLAlchemy(model_class=Base)
db.init_app(app)

STARTER_CONFIG_PATH = "data/persist/starter_config.json"

class ServerConfig(db.Model):
	key = db.Column(db.String(80), primary_key=True)
	value = db.Column(db.Text, nullable=False)

def _env_bool(name: str, default: bool) -> bool:
	val = os.environ.get(name)
	if val is None:
		return default
	return val.strip().lower() in ("1", "true", "yes", "on")

def _env_int(name: str, default: int) -> int:
	val = os.environ.get(name)
	if val is None:
		return default
	try:
		return max(0, int(val))
	except ValueError:
		return default

def DefaultStarterConfig() -> dict:
	return {
		"enabled": _env_bool("STARTER_ENABLED", True),
		"gems": _env_int("STARTER_GEMS", 999999),
		"wishbones": _env_int("STARTER_WISHBONES", 999999),
		"gold": _env_int("STARTER_GOLD", 999999),
		"craft_coins": _env_int("STARTER_CRAFT_COINS", 999999),
		"auto_ban_pvp_hack": _env_bool("AUTO_BAN_PVP_HACK", False),
		"skip_tutorials": _env_bool("STARTER_SKIP_TUTORIALS", False),
	}

def _normalize_starter_cfg(raw: dict, defaults: dict) -> dict:
	return {
		"enabled": bool(raw.get("enabled", defaults["enabled"])),
		"gems": max(0, int(raw.get("gems", defaults["gems"]))),
		"wishbones": max(0, int(raw.get("wishbones", defaults["wishbones"]))),
		"gold": max(0, int(raw.get("gold", defaults["gold"]))),
		"craft_coins": max(0, int(raw.get("craft_coins", defaults["craft_coins"]))),
		"auto_ban_pvp_hack": bool(raw.get("auto_ban_pvp_hack", defaults["auto_ban_pvp_hack"])),
		"skip_tutorials": bool(raw.get("skip_tutorials", defaults["skip_tutorials"])),
	}

def LoadStarterConfig() -> dict:
	defaults = DefaultStarterConfig()
	if _env_bool("STARTER_ENV_OVERRIDE", False):
		return defaults
	# Prefer database storage so edits in /admin/starter persist across ephemeral cloud restarts
	try:
		with app.app_context():
			row = db.session.get(ServerConfig, "starter_config")
			if row is not None:
				return _normalize_starter_cfg(json.loads(row.value), defaults)
	except Exception:
		pass
	# Fallback to local JSON file (and seed DB when available)
	if os.path.exists(STARTER_CONFIG_PATH):
		try:
			with open(STARTER_CONFIG_PATH, "r", encoding="utf-8") as f:
				cfg = _normalize_starter_cfg(json.load(f), defaults)
			SaveStarterConfig(cfg)
			return cfg
		except Exception:
			pass
	return SaveStarterConfig(defaults)

def SaveStarterConfig(cfg: dict) -> dict:
	defaults = DefaultStarterConfig()
	clean = _normalize_starter_cfg(cfg, defaults)
	try:
		with app.app_context():
			row = db.session.get(ServerConfig, "starter_config")
			if row is None:
				row = ServerConfig(key="starter_config", value=json.dumps(clean))
				db.session.add(row)
			else:
				row.value = json.dumps(clean)
			db.session.commit()
	except Exception:
		pass
	try:
		os.makedirs(os.path.dirname(STARTER_CONFIG_PATH), exist_ok=True)
		with open(STARTER_CONFIG_PATH, "w", encoding="utf-8") as f:
			json.dump(clean, f, indent=2)
	except Exception:
		pass
	return clean

def SplitHardCurrency(total_gems: int):
	total_gems = max(0, int(total_gems))
	# Split between PaidHardCurrency and FreeHardCurrency when high so neither hits
	# the original client's PvPHackThreshold (998900) even without updated blueprints.
	if total_gems >= 900000:
		paid = total_gems // 2
		free = total_gems - paid
		return paid, free
	return 0, total_gems

def _load_misc_param(param_name: str, default):
	try:
		with open("data/persist/blueprints/db_MiscParams.json", "r", encoding="utf-8") as f:
			rows = json.load(f)
		for row in rows:
			if row.get("Parameter") == param_name and "Value" in row:
				return row["Value"]
	except Exception:
		pass
	return default

def _load_expedition_param(param_name: str, default):
	try:
		with open("data/persist/blueprints/db_ExpeditionParams.json", "r", encoding="utf-8") as f:
			rows = json.load(f)
		for row in rows:
			if row.get("Parameter") == param_name and "Value" in row:
				return row["Value"]
	except Exception:
		pass
	return default

def _load_start_decks():
	fallback = {
		"StartDeck": ["CornBall_Base", "CornEyeBat_Base", "CornWall_Base", "CornWorm_Base"],
		"StartDeck_Plains": ["CoolDog_Base", "ManowarElf_Base", "WizardElf_Base", "Pig_Base"],
		"StartDeck_Niceland": ["HeartAngel_Base", "CottonEyeBat_Base", "SnakeMint_Base", "CottonCutie_Base"],
	}
	try:
		with open("data/persist/blueprints/db_QuestLoadouts.json", "r", encoding="utf-8") as f:
			rows = json.load(f)
		decks = {"StartDeck": [], "StartDeck_Plains": [], "StartDeck_Niceland": []}
		cur_id = None
		for row in rows:
			lid = row.get("LoadoutID")
			if lid and lid != "^":
				cur_id = lid
			if cur_id in decks and row.get("CreatureID"):
				decks[cur_id].append(row["CreatureID"])
		if all(len(v) > 0 for v in decks.values()):
			return decks
	except Exception:
		pass
	return fallback

def EncodeGameData(username: str, game_dict: dict) -> str:
	# Use compact separators (',', ':') so Session.cs's IndexOf("HasAuthenticated")+2 works safely
	json_str = json.dumps(game_dict, separators=(',', ':'), ensure_ascii=False)
	compressed = gzip.compress(json_str.encode("utf-8"))
	encoded = base64.b64encode(compressed).decode("ascii")
	return f"username={username}&data={encoded}"

def BuildStarterSave(username: str, cfg: dict = None) -> str:
	if cfg is None:
		cfg = LoadStarterConfig()
	now_ts = int(time.time())
	paid_gems, free_gems = SplitHardCurrency(cfg.get("gems", 999999))
	gold = max(0, int(cfg.get("gold", 999999)))
	wishbones = max(0, int(cfg.get("wishbones", 999999)))
	craft_coins = max(0, int(cfg.get("craft_coins", 999999)))

	starting_inv_space = int(_load_misc_param("StartingInventorySpace", 25))
	starting_ally_space = int(_load_misc_param("StartingAllyBoxSpace", 30))
	starting_loadout_count = int(_load_misc_param("StartingLoadoutCount", 5))
	active_calendar = str(_load_misc_param("ActiveCalendar", "A"))
	starting_expedition_slots = int(_load_expedition_param("StartingExpeditionSlots", 2))

	decks = _load_start_decks()
	inventory = []
	loadout_creature_ids = [[], [], []]
	uid = 1
	for deck_idx, deck_key in enumerate(["StartDeck", "StartDeck_Plains", "StartDeck_Niceland"]):
		for creature_id in decks[deck_key]:
			inventory.append({
				"_T": "CR",
				"ID": creature_id,
				"UniqueID": uid,
				"Xp": 0,
				"Favorite": 0,
				"Passive": 1,
				"PassiveFeeds": 0,
				"StarRating": 1,
			})
			if len(loadout_creature_ids[deck_idx]) < 5:
				loadout_creature_ids[deck_idx].append(uid)
			uid += 1

	loadouts = []
	for i in range(max(3, starting_loadout_count)):
		entry = {"LeaderID": "Leader_Jake"}
		if i < 3:
			for slot_idx, c_uid in enumerate(loadout_creature_ids[i]):
				entry[f"CreatureID{slot_idx}"] = c_uid
		loadouts.append(entry)

	save_dict = {
		"PlayerName": username,
		"MultiplayerPlayerName": "",
		"PlayerInfoVersion": 1,
		"HasAuthenticated": 1,
		"ReadWriteParam": 1981,
		"SelectedLoadout": 0,
		"SelectedInitFaction": "Red",
		"MyHelperCreatureID": -1,
		"SoftCurrency": gold,
		"CustomizationCurrency": craft_coins,
		"PaidHardCurrency": paid_gems,
		"FreeHardCurrency": free_gems,
		"TitleDisplayTime": 41592,
		"MapClickInterval": 65358,
		"PvpCurrency": wishbones,
		"RankXP": 0,
		"StaminaTime": 0,
		"PvpStaminaTime": 0,
		"ExtraQuestStamina": 0,
		"ExtraPvpStamina": 0,
		"InventorySpace": starting_inv_space,
		"AllyBoxSpace": starting_ally_space,
		"TopCompletedQuestId": 0,
		"TopShownCompletedQuestId": 0,
		"PvpBattles": 0,
		"FriendInvites": 0,
		"QuestSelectScrollPos": 0,
		"LastAccessUTC": now_ts,
		"InstalledDate": now_ts,
		"RandomDungeonLevel": 1,
		"LastKnownLocation": "",
		"PlayersLastSavedLevel": 1,
		"MultiplayerLevel": -1,
		"InviteGroup": 0,
		"BestMultiplayerLevel": -1,
		"PointsInMultiplayerLevel": 0,
		"MultiplayerWinStreak": 0,
		"PvpRankRewardsGranted": -1,
		"PvpPlayed": 0,
		"PvpMatchStarted": 0,
		"Zxcvbnm": 0,
		"TownTiltCam": 1,
		"InviteCodeRedeemed": 0,
		"CDExpeditionSlots": starting_expedition_slots,
		"DateOfBirth": 0,
		"ConfirmedTOSVersion": 0,
		"SaleShowCooldown": 0,
		"SaleEndTime": 0,
		"SaleRestartCooldown": 0,
		"UIDFixApplied": 1,
		"RankUpInventoryGiven": 0,
		"selectedLang": "",
		"SelectedPortrait": "Default",
		"SelectedCardBack": "Default",
		"Unlocks": ["TBuilding_Quests", "Lab_Fusion"],
		"Leaders": [{"ID": "Leader_Jake", "Skin": "Leader_Jake", "OwnedSkins": []}],
		"Inventory": inventory,
		"Mails": [],
		"Collection": [],
		"CardCollection": [],
		"EvoMatCollection": [],
		"XPMatCollection": [],
		"Loadouts": loadouts,
		"TutorialsDone": GetAllTutorialBlocks() if cfg.get("skip_tutorials", False) else [],
		"CreatureSort": [{"Sort": 0, "Rv": 0}],
		"ExCardSort": [{"Sort": 0, "Rv": 0}],
		"HelperSort": [{"Sort": 2, "Rv": 0}],
		"FBInviteRewards": [],
		"DeletedMail": [],
		"SpecialQuests": {},
		"CardBacks": ["Default"],
		"Portraits": [],
		"Titles": [],
		"Badges": [],
		"SpeedUps": [],
		"DungeonMaps": {},
		"BattleHistory": [],
		"IgnoredPlayers": [],
		"Sales": [],
		"GachaCooldowns": [],
		"GachaKeys": [],
		"ActiveCalendar": active_calendar,
		"OneTimeCalendarDaysClaimed": 0,
	}
	return EncodeGameData(username, save_dict)

DEFAULT_TUTORIAL_BLOCKS = [
	"IntroBattle", "Q1", "Q1Conditions", "UseEditDeck", "Q2", "Q2Conditions",
	"UseGacha", "EquipGacha", "Bank", "XpFusion", "CardEquip", "Enhance",
	"Evo", "Pvp", "Sell", "ExpedIntro", "Dungeon", "Collections",
	"Social", "Stamina", "BuyHero", "Revive", "DungeonMap", "TeamCost",
]

def GetAllTutorialBlocks() -> list:
	blocks = []
	seen = set()
	try:
		with open("data/persist/blueprints/db_Tutorials.json", "r", encoding="utf-8") as f:
			rows = json.load(f)
		for row in rows:
			block = row.get("Block")
			if isinstance(block, str) and block and block not in seen:
				seen.add(block)
				blocks.append(block)
	except Exception:
		pass
	if not blocks:
		return list(DEFAULT_TUTORIAL_BLOCKS)
	return blocks

def SkipAllTutorialsInSave(username: str, raw_game):
	game = DecryptGameData(raw_game)
	if game is None:
		return None
	existing = game.get("TutorialsDone")
	if not isinstance(existing, list):
		existing = []
	merged = list(existing)
	seen = set(merged)
	for block in GetAllTutorialBlocks():
		if block not in seen:
			seen.add(block)
			merged.append(block)
	game["TutorialsDone"] = merged
	return EncodeGameData(username, game)

def ApplyCurrenciesToSave(username: str, raw_game, gems: int, wishbones: int, gold: int, craft_coins: int) -> str:
	game = DecryptGameData(raw_game)
	if game is None:
		return BuildStarterSave(username, {
			"enabled": True,
			"gems": gems,
			"wishbones": wishbones,
			"gold": gold,
			"craft_coins": craft_coins,
		})
	paid_gems, free_gems = SplitHardCurrency(gems)
	game["SoftCurrency"] = max(0, int(gold))
	game["PaidHardCurrency"] = paid_gems
	game["FreeHardCurrency"] = free_gems
	game["PvpCurrency"] = max(0, int(wishbones))
	game["CustomizationCurrency"] = max(0, int(craft_coins))
	game["TitleDisplayTime"] = 41592
	game["MapClickInterval"] = 65358
	game["Zxcvbnm"] = 0
	game["InviteGroup"] = 0
	return EncodeGameData(username, game)

badcharaters = ['/', '\\', ':', '*', '?', '"', '<', '>', '|', ";", "%", "^", "&", "(", ")", "{", "}", "[", "]", ".", ",", "'", "`", "!", "$", "#", "@", "+", "="]

maintenance = False

@app.route("/static/version.txt")
def PersistVersion():
	with open("data/persist/version.txt", "r") as f:
		pc_version = f.read()
	with open("data/persist/android_version.txt", "r") as f:
		android_version = f.read()
  
	data = {
		"maintenance_mode": "yes" if maintenance else "no",
		"message": "Card Wars Kingdom is currently undergoing maintenance.\n\nPlease try again later.",
		"icon": "",
		"clickable": "yes",
		"android_version": android_version,
		"version": pc_version,
		"android_url": "https://github.com/shishkabob27/CardWarsKingdom/releases",
		"pc_url": "https://github.com/shishkabob27/CardWarsKingdom/releases",
	}
	return json.dumps(data)

class AdminActivity(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    time = db.Column(db.Integer, nullable=False, default=lambda: int(time.time()))
    message = db.Column(db.Text, nullable=True)

def DiscordWebhookMessage(message):
    
	newActivity = AdminActivity(
		time=int(time.time()),
		message=message
	)
	db.session.add(newActivity)
	db.session.commit()
    
	#check if the file exists
	if not os.path.exists("discordwebhookurl"):
		return
	else:
		with open("discordwebhookurl", "r") as f:
			url = f.read()
	try:
		webhook = discord_webhook.DiscordWebhook(url=url, content=message)
		webhook.execute()
	except:
		Log("admin", "Failed to send webhook message: " + message)
		pass
 
class Admin(UserMixin, db.Model):
	username: Mapped[str] = mapped_column(db.String(80), primary_key=True, unique=True, nullable=False)
	password: Mapped[str] = mapped_column(db.String(80), nullable=False)
	rank: Mapped[int] = mapped_column(db.Integer, nullable=False)
 
	def get_id(self):
		return str(self.username)
 
@login_manager.user_loader
def load_user(user_id):
	return db.session.get(Admin, user_id)
 
def EnsureDefaultAdmin():
	if not Admin.query.first():
		admin_user = re.sub(r'[^a-zA-Z0-9]', '', os.environ.get("ADMIN_USERNAME", "admin")) or "admin"
		env_password = os.environ.get("ADMIN_PASSWORD")
		admin_pass = env_password if env_password else ''.join(random.choices(string.ascii_letters + string.digits, k=24))
		newAdmin = Admin(username=admin_user, password=bcrypt.generate_password_hash(admin_pass).decode('utf-8'), rank=0)
		db.session.add(newAdmin)
		db.session.commit()
		Log("server", f"Created admin account: {admin_user}")
		if env_password:
			print(f"Admin account created! Username: {admin_user} (using ADMIN_PASSWORD env var)", flush=True)
		else:
			print(f"Admin account created! Username: {admin_user}, Password: {admin_pass}", flush=True)

@app.route("/admin", methods=['GET', 'POST'])
def AdminPage():
	EnsureDefaultAdmin()
    
	if request.method == 'GET':
		if current_user.is_authenticated:
			if not isAdmin(current_user):
				return abort(404)
			return redirect("/admin/home")
		else:
			return render_template('admin_login.html')
	if request.method == 'POST':
		username = request.form['username']
		password = request.form['password']
		username = re.sub(r'[^a-zA-Z0-9]', '', username)
		db_user = Admin.query.filter_by(username=username).first()
		if db_user is None:
			return make_response("Invalid Username or Password!", 400)
		if not bcrypt.check_password_hash(db_user.password, password):
			return make_response("Invalid Password or Username!", 400)
		login_user(db_user, remember=True)
		return redirect("/admin")

def isAdmin(user):
	if not user.is_authenticated:
		return False
	db_user = Admin.query.filter_by(username=user.username).first()
	return db_user is not None

@login_required
@app.route("/admin/home")
def AdminHome():
	if not isAdmin(current_user):
		return abort(404)

	adminActivity = AdminActivity.query.order_by(AdminActivity.time).all()
	#convert time
	for log in adminActivity:
		log.time = datetime.fromtimestamp(log.time, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
  
	#reverse list
	adminActivity.reverse()
		
	return render_template('admin_home.html', Activity=adminActivity)

@login_required
@app.route("/admin/versions" , methods=['GET', 'POST'])
def AdminVersions():
	if not isAdmin(current_user):
		return abort(404)

	if request.method == 'GET':
		
		return render_template('admin_versions.html' , pc_version=open("data/persist/version.txt", "r").read(), android_version=open("data/persist/android_version.txt", "r").read())
	elif request.method == 'POST':
		form = request.form
		form = {k: v[0] if len(v) == 1 else v for k, v in form.items()}
  
		if "pc_version" not in form or form["pc_version"] == "":
			return make_response("Invalid PC version!", 400)
		if "android_version" not in form or form["android_version"] == "":
			return make_response("Invalid Android version!", 400)

		#update version.txt
		with open("data/persist/version.txt", "w") as f:
			f.write(form["pc_version"])
		with open("data/persist/android_version.txt", "w") as f:
			f.write(form["android_version"])
  
		return redirect("/admin/versions")

@login_required
@app.route("/admin/server")
def AdminServer():
	if not isAdmin(current_user):
		return abort(404)

	#create backup folder if it doesn't exist
	if not os.path.exists("backup"):
		os.makedirs("backup")
 
	#get last backup in folder
	last_backup_time = 0
	last_backup_file = ""
	for file in os.listdir("backup"):
		if file.endswith(".zip"):
			file_time = int(file.replace(".zip", "").replace("-", "").replace("_", ""))
			if file_time > last_backup_time:
				last_backup_time = file_time
				last_backup_file = file.replace(".zip", "")
   
	if last_backup_file == "":
		last_backup = "Never"
	else:
		last_backup = time_ago_string(datetime.strptime(last_backup_file, "%Y-%m-%d_%H-%M-%S"))
    
	return render_template('admin_server.html', last_backup=last_backup)

def time_ago_string(date_time):
    now = datetime.now()
    time_difference = now - date_time

    # Extracting hours and minutes
    hours = time_difference.seconds // 3600
    minutes = (time_difference.seconds // 60) % 60

    if time_difference.days > 0:
        return f"{time_difference.days} days ago"
    elif hours > 0:
        return f"{hours} {'hour' if hours == 1 else 'hours'} ago"
    elif minutes > 0:
        return f"{minutes} {'minute' if minutes == 1 else 'minutes'} ago"
    else:
        return f"{time_difference.seconds} seconds ago"
    
@login_required
@app.route("/admin/server/backup")
def AdminBackup():
	if not isAdmin(current_user):
		return abort(404)

	backup = Backup()
	if not backup:
		return make_response("Failed to backup", 400)
	return redirect("/admin/server")

@login_required
@app.route("/admin/server/pull")
def AdminGitPull():
	if not isAdmin(current_user):
		return abort(404)

	Log("admin", current_user.username + " pulled from git.")
	
	#Git pull and return response
	output = subprocess.check_output(["git", "pull"])
 
	Log("admin", "Pulled from git. Output: " + output.decode("utf-8"))
 
	#TODO: restart server
	
	return make_response(output.decode("utf-8"), 200)

@login_required
@app.route("/admin/createadmin", methods=['GET', 'POST'])
def AdminCreateAdmin():
	if not isAdmin(current_user):
		return abort(404)

	if request.method == 'GET':
		return render_template('admin_createadmin.html')
	if request.method == 'POST':
		username = request.form['username']
		rank = request.form['rank']
  
		#create random password
		password = secrets.token_urlsafe(24)
		new_admin = Admin(username=username, password=bcrypt.generate_password_hash(password).decode('utf-8'), rank=int(rank))
		db.session.add(new_admin)
		db.session.commit()

		Log("admin", current_user.username + " created admin: " + username + " with rank: " + rank)
		return "Admin created! Username: " + username + " Password: " + password

@login_required
@app.route("/admin/starter", methods=['GET', 'POST'])
def AdminStarter():
	if not isAdmin(current_user):
		return abort(404)

	saved_notice = None
	if request.method == 'POST':
		action = request.form.get('action', 'save')
		try:
			gems = max(0, int(request.form.get('gems', 999999)))
			wishbones = max(0, int(request.form.get('wishbones', 999999)))
			gold = max(0, int(request.form.get('gold', 999999)))
			craft_coins = max(0, int(request.form.get('craft_coins', 999999)))
		except ValueError:
			return make_response("Currency amounts must be valid non-negative integers!", 400)

		cfg = SaveStarterConfig({
			"enabled": request.form.get('enabled') == 'on',
			"gems": gems,
			"wishbones": wishbones,
			"gold": gold,
			"craft_coins": craft_coins,
			"auto_ban_pvp_hack": request.form.get('auto_ban_pvp_hack') == 'on',
			"skip_tutorials": request.form.get('skip_tutorials') == 'on',
		})
		Log("admin", f"{current_user.username} updated starter config: {cfg}")

		if action == 'apply_all':
			updated = 0
			for p in Player.query.all():
				p.game = ApplyCurrenciesToSave(p.username, p.game, cfg["gems"], cfg["wishbones"], cfg["gold"], cfg["craft_coins"])
				updated += 1
			db.session.commit()
			Log("admin", f"{current_user.username} applied starter currencies to {updated} existing players")
			saved_notice = f"Saved config and updated {updated} existing player(s)!"
		elif action == 'skip_tutorials_all':
			updated = 0
			for p in Player.query.all():
				updated_save = SkipAllTutorialsInSave(p.username, p.game)
				if updated_save is not None:
					p.game = updated_save
					updated += 1
			db.session.commit()
			Log("admin", f"{current_user.username} skipped all tutorials for {updated} existing players")
			saved_notice = f"Saved config and marked all tutorials completed for {updated} existing player(s)!"
		else:
			saved_notice = "Saved starter currency configuration!"

	cfg = LoadStarterConfig()
	return render_template('admin_starter.html', cfg=cfg, saved_notice=saved_notice)

@login_required
@app.route("/admin/players")
def AdminPlayers():
	if not isAdmin(current_user):
		return abort(404)

	players = Player.query.all()
	
	#convert player to dict
	players = [player.as_dict() for player in players]
 
	#show any player that has save data (including newly registered players)
	players = [player for player in players if player["game"] is not None]
 
	#remove any player that is banned
	players = [player for player in players if not IsUserBanned(player["username"])]
	
	for player in players:
		last_online_val = player["last_online"] if player["last_online"] is not None else 0
		player["last_online"] = datetime.fromtimestamp(last_online_val, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
		if player["leader_level"] is None:
			player["leader_level"] = 0
  
		#if player's multiplayer name is empty, attempt to get it from their game
		if not player["multiplayer_name"]:
			player["multiplayer_name"] = GetNameFromSave(player["game"]) or player["username"]

	sortQuery = request.args.get('sort')
 
	if sortQuery is not None:
		players = sorted(players, key=lambda player: player.get(sortQuery) or 0, reverse=True)
	else:
		players = players[::-1]
	
	return render_template('admin_players.html', players=players, player_count=len(players))

def GetNameFromSave(save):
    
	try:
		game = DecryptGameData(save)
	except Exception:
		return None
	if game is None:
		return None
	return game.get("MultiplayerPlayerName")

@login_required
@app.route("/admin/players/<player>")
def AdminPlayer(player):
	if not isAdmin(current_user):
		return abort(404)

	player = Player.query.filter_by(username=player).first()
 
	if player is None:
		return make_response("No player found!", 404)

	player = player.as_dict()
 
	last_online_val = player["last_online"] if player["last_online"] is not None else 0
	player["last_online"] = datetime.fromtimestamp(last_online_val, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
	
	game = None
	try:
		game = DecryptGameData(player["game"])
		if not player["multiplayer_name"] and game is not None:
			player["multiplayer_name"] = game.get("MultiplayerPlayerName") or player["username"]
	except Exception:
		Log("admin", "Failed to decrypt player game data for player: " + player["username"])
		game = None   
 
	if game is None:
		return render_template('admin_player.html', player=player, is_banned=IsUserBanned(player["username"])) 

	battle_history = list(game.get("BattleHistory") or [])
	battle_history.sort(key=lambda x: x.get("recordTime", 0))
	
	for battle in battle_history:
		battle["recordTime"] = datetime.fromtimestamp(battle.get("recordTime", 0), tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
  
	#fix device name
	if player["devicename"] is not None:
		player["devicename"] = re.sub(r'%[0-9A-Fa-f]{2}', lambda m: chr(int(m.group(0)[1:], 16)), player["devicename"])
  
	Inventory = game.get("Inventory")
	
	#remove all items that are not creatures
	if Inventory is not None:
		Inventory = [item for item in Inventory if isinstance(item, dict) and item.get("_T") == "CR"]
 
	hard_currency = int(game.get("PaidHardCurrency", 0)) + int(game.get("FreeHardCurrency", 0))
	installed_ts = int(game.get("InstalledDate", 0))
	all_tutorial_blocks = GetAllTutorialBlocks()
	tutorials_done = game.get("TutorialsDone")
	if not isinstance(tutorials_done, list):
		tutorials_done = []
	all_tutorials_done = all(b in tutorials_done for b in all_tutorial_blocks)
	return render_template(
		'admin_player.html',
		player=player,
		is_banned=IsUserBanned(player["username"]),
		SoftCurrency=int(game.get("SoftCurrency", 0)),
		HardCurrency=hard_currency,
		PvpCurrency=int(game.get("PvpCurrency", 0)),
		CustomizationCurrency=int(game.get("CustomizationCurrency", 0)),
		InstalledDate=datetime.fromtimestamp(installed_ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
		PVPBanned=bool(game.get("Zxcvbnm", 0)),
		MultiplayerLevel=game.get("MultiplayerLevel", -1),
		InventorySpace=game.get("InventorySpace", 25),
		TutorialsDone=tutorials_done,
		TutorialBlocksTotal=len(all_tutorial_blocks),
		AllTutorialsDone=all_tutorials_done,
		tutorials_skipped=request.args.get("tutorials_skipped") == "1",
		BattleHistory=battle_history,
		DeviceName=player["devicename"],
		Inventory=Inventory,
	)

@login_required
@app.route("/admin/players/<player>/skip-tutorials", methods=['POST'])
def AdminPlayerSkipTutorials(player):
	if not isAdmin(current_user):
		return abort(404)

	db_player = Player.query.filter_by(username=player).first()
	if db_player is None:
		return make_response("No player found!", 404)

	updated_save = SkipAllTutorialsInSave(db_player.username, db_player.game)
	if updated_save is None:
		return make_response("Player has no valid save data!", 400)

	db_player.game = updated_save
	db.session.commit()
	Log("admin", f"{current_user.username} skipped all tutorials for {db_player.username}")
	return redirect("/admin/players/" + db_player.username + "?tutorials_skipped=1")

@login_required
@app.route("/admin/players/<player>/currencies", methods=['POST'])
def AdminPlayerCurrencies(player):
	if not isAdmin(current_user):
		return abort(404)

	db_player = Player.query.filter_by(username=player).first()
	if db_player is None:
		return make_response("No player found!", 404)

	try:
		gems = max(0, int(request.form.get('gems', 0)))
		wishbones = max(0, int(request.form.get('wishbones', 0)))
		gold = max(0, int(request.form.get('gold', 0)))
		craft_coins = max(0, int(request.form.get('craft_coins', 0)))
	except ValueError:
		return make_response("Invalid currency value!", 400)

	db_player.game = ApplyCurrenciesToSave(db_player.username, db_player.game, gems, wishbones, gold, craft_coins)
	db.session.commit()
	Log("admin", f"{current_user.username} set currencies for {db_player.username}: Gems={gems}, Wishbones={wishbones}, Gold={gold}, CraftCoins={craft_coins}")
	return redirect("/admin/players/" + db_player.username)

@login_required
@app.route("/admin/players/<player>/game")
def AdminPlayerGame(player):
	if not isAdmin(current_user):
		return abort(404)

	player = Player.query.filter_by(username=player).first()
 
	if player is None:
		return make_response("No player found!", 404)

	player = player.as_dict()
 
	try:
		game = DecryptGameData(player["game"])
		if isinstance(game, dict):
			game = json.dumps(game, indent=2, ensure_ascii=False)
	except Exception: #save is most likely not encrypted
		game = player["game"]

 
	if game is None:
		return make_response("No game found!", 404)

	return render_template('admin_player_game.html', game=game, player_id=player["username"])

@login_required
@app.route("/admin/players/<player>/game/edit", methods=['POST'])
def AdminPlayerGameEdit(player):
	if not isAdmin(current_user):
		return abort(404)

	player = Player.query.filter_by(username=player).first()
 
	if player is None:
		return make_response("No player found!", 404)

	raw_text = request.form['player_game'].strip()
	if raw_text.startswith("username="):
		player.game = raw_text
	else:
		try:
			parsed = json.loads(raw_text)
		except Exception as e:
			return make_response(f"Invalid JSON: {e}", 400)
		player.game = EncodeGameData(player.username, parsed)
	db.session.commit()
 
	Log("admin", current_user.username + " edited game data for player: " + player.username)
 
	return redirect("/admin/players/" + player.username)

def DecryptGameData(game):
	if game is None or game == b"" or game == b" " or game == "" or game == " ":
		return None
	if isinstance(game, bytes):
		input_str = game.decode("utf-8", errors="replace")
	else:
		input_str = str(game)

	stripped = input_str.strip()
	if stripped.startswith("{"):
		decoded_data = stripped
	else:
		index = input_str.find("&data=")
		encoded_data = input_str[index + 6:] if index != -1 else input_str
		try:
			array = base64.b64decode(encoded_data)
			with gzip.GzipFile(fileobj=BytesIO(array), mode='rb') as gz:
				decoded_data = gz.read().decode("utf-8")
		except Exception:
			Log("admin", "Failed to decrypt game data")
			return None

	#attempt to clean trailing commas produced by original Unity serializer
	decoded_data = decoded_data.replace(',}', '}').replace(',],', '],').replace(',]', ']').replace(',,', ',')

	return json.loads(decoded_data)

@login_required
@app.route("/admin/players/<player>/<action>")
def AdminPlayerAction(player, action):
	if not isAdmin(current_user):
		return abort(404)

	Log("admin", current_user.username + " performed " + action + " on " + player)
		
	if action == "ban":
		#check if player id is in banlist, if not, add it
		if not IsUserBanned(player):
			newban = Bans(username=player, bantype="userid", author=current_user.username, time=int(time.time()))
			db.session.add(newban)
			db.session.commit()
	elif action == "unban":
		#check if player id is in banlist, if yes, remove it
		if IsUserBanned(player):
			player_check = Bans.query.filter_by(username=player).first()
			db.session.delete(player_check)
			db.session.commit()
	else:
		return make_response("Invalid action!", 400)

	DiscordWebhookMessage(current_user.username + " performed " + action + " on ID: " + player)
	return redirect("/admin/players/" + player)

def SystemBan(username):
	Log("admin", "SYSTEM BANNED " + username)
	if not IsUserBanned(username):
		newban = Bans(username=username, bantype="userid", author="SYSTEM", time=int(time.time()))
		db.session.add(newban)
		db.session.commit()
		DiscordWebhookMessage("SYSTEM performed ban on ID: " + username)

@login_required
@app.route("/admin/ipban/<ip>/unban")
def AdminIPBan(ip):
	if not isAdmin(current_user):
		return abort(404)

	Log("admin", current_user.username + " performed unban on " + ip)
	
	player_check = Bans.query.filter_by(username=ip).first()
	db.session.delete(player_check)
	db.session.commit()
 
	DiscordWebhookMessage(current_user.username + " performed unban on IP: " + ip)
	return redirect("/admin/bannedips")
  
@login_required
@app.route("/admin/ipban", methods=['POST'])
def AdminIPBanAction():
	if not isAdmin(current_user):
		return abort(404)

	Log("admin", current_user.username + " performed ban on " + request.form['ip'])
	
	newban = Bans(username=request.form['ip'], bantype="ip", author=current_user.username, time=int(time.time()))
	db.session.add(newban)
	db.session.commit()
 
	DiscordWebhookMessage(current_user.username + " performed ban on IP: " + request.form['ip'])
	return redirect("/admin/bannedips")
  

@login_required
@app.route("/admin/bannedplayers")
def AdminBannedPlayers():
	if not isAdmin(current_user):
		return abort(404)

	bans = Bans.query.filter_by(bantype="userid").all()
	bans = [ban.as_dict() for ban in bans]
	
	#get player name
	for ban in bans:
		ban["multiplayer_name"] = Player.query.filter_by(username=ban["username"]).first().multiplayer_name
		if ban["multiplayer_name"] is None:
			ban["multiplayer_name"] = GetNameFromSave(Player.query.filter_by(username=ban["username"]).first().game)
		if ban["time"] is not None:
			ban["time"] = datetime.fromtimestamp(ban["time"], tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
 
	return render_template('admin_bannedplayers.html', bans=bans)

@login_required
@app.route("/admin/bannedips")
def AdminBannedIPs():
	if not isAdmin(current_user):
		return abort(404)

	bans = Bans.query.filter_by(bantype="ip").all()
	bans = [ban.as_dict() for ban in bans]
 
	for ban in bans:
		ban["time"] = datetime.fromtimestamp(ban["time"], tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
	return render_template('admin_bannedips.html', bans=bans)

@login_required
@app.route("/admin/maintenance")
def AdminMaintenance():
	if not isAdmin(current_user):
		return abort(404)

	return render_template('admin_maintenance.html', maintenance=maintenance)

@login_required
@app.route("/admin/maintenance/<action>")
def AdminMaintenanceAction(action):
	if not isAdmin(current_user):
		return abort(404)

	global maintenance
	if action == "enable":
		maintenance = True
	elif action == "disable":
		maintenance = False
	Log("admin", current_user.username + " updated maintenance mode to " + ("on" if maintenance else "off"))
	return redirect("/admin/maintenance")

@app.route("/admin/logout")
def AdminLogout():
	logout_user()
	return redirect("/admin")

def Backup():
	#get date and time
	now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
	os.makedirs("backup/" + now, exist_ok=True)
 
	#copy database if sqlite file exists
	if os.path.exists("instance/cardwarskingdom.db"):
		shutil.copy("instance/cardwarskingdom.db", f"backup/{now}/cardwarskingdom.db")
 
	#copy persist folder
	if os.path.exists("data/persist"):
		shutil.copytree("data/persist", f"backup/{now}/persist")
 
	#zip
	shutil.make_archive("backup/" + now, 'zip', "backup/" + now)
 
	#delete folder
	shutil.rmtree("backup/" + now)
	
	Log("admin", "Backed up")
	
	return True

@login_required
@app.route("/admin/misc")
def AdminMisc():
	if not isAdmin(current_user):
		return abort(404)

	return render_template('admin_misc.html')

@login_required
@app.route("/admin/logs/delete/olderthan/<days>")
def AdminLogsDeleteOlderThan(days):
	if not isAdmin(current_user):
		return abort(404)

	#convert days to seconds
	days = int(days)
	seconds = days * 86400

	#delete logs older than x days
	db.session.query(Logs).filter(Logs.time < int(time.time()) - seconds).delete()
	db.session.commit()
 
	Log("admin", current_user.username + " deleted logs older than " + str(days) + " days")
 
	return redirect("/admin/logs")

@login_required
@app.route("/admin/upsight/delete/olderthan/<days>")
def AdminUpsightDeleteOlderThan(days):
	if not isAdmin(current_user):
		return abort(404)

	#convert days to seconds
	days = int(days)
	seconds = days * 86400

	#delete logs older than x days
	db.session.query(UpsightLogs).filter(UpsightLogs.time < int(time.time()) - seconds).delete()
	db.session.commit()
 
	Log("admin", current_user.username + " deleted upsight logs older than " + str(days) + " days")
 
	return redirect("/admin/upsight")

@login_required
@app.route("/admin/logs", methods=['GET'])
def AdminLogs():
	if not isAdmin(current_user):
		return abort(404)    

	perpage = 20
	pagerequest = request.args.get('page', 1, type=int)
	query = request.args.get('query', '', type=str)
	logs = db.paginate(db.select(Logs).order_by(Logs.id.desc()), page=pagerequest, per_page=perpage)
	
	if query != '':
		logs = db.paginate(db.select(Logs).filter(Logs.player == query).order_by(Logs.id.desc()), page=pagerequest, per_page=perpage)
		
	return render_template('admin_logs.html', logs=logs, query=query)

@login_required
@app.route("/admin/upsight", methods=['GET'])
def AdminUpsight():
	if not isAdmin(current_user):
		return abort(404)

	perpage = 20
	pagerequest = request.args.get('page', 1, type=int)
	query = request.args.get('query', '', type=str)
	logs = db.paginate(db.select(UpsightLogs).order_by(UpsightLogs.id.desc()), page=pagerequest, per_page=perpage)
	
	if query != '':
		logs = db.paginate(db.select(UpsightLogs).filter(UpsightLogs.player_id == query).order_by(UpsightLogs.id.desc()), page=pagerequest, per_page=perpage)
  
	#convert time
	for log in logs.items:
		log.time = datetime.fromtimestamp(log.time)
		
	return render_template('admin_upsight.html', logs=logs, query=query)

class Bans(db.Model):
	username = db.Column(db.String(80), primary_key=True)
	bantype = db.Column(db.String(80), nullable=False)
	author = db.Column(db.String(80), nullable=True)
	time = db.Column(db.Integer, nullable=True, default=lambda: int(time.time()))
	
	def as_dict(self):
		return {c.name: getattr(self, c.name) for c in self.__table__.columns}

class Logs(db.Model):
	id = db.Column(db.Integer, primary_key=True)
	date = db.Column(db.String(80), nullable=False)
	time = db.Column(db.String(80), nullable=False)
	player = db.Column(db.String(80), nullable=False)
	ip = db.Column(db.String(80), nullable=True)
	message = db.Column(db.Text, nullable=False)
 
class UpsightLogs(db.Model):
	id = db.Column(db.Integer, primary_key=True)
	player_id = db.Column(db.String(80), nullable=False)
	time = db.Column(db.Integer, nullable=False, default=lambda: int(time.time()))
	event = db.Column(db.String(80), nullable=False)
	action = db.Column(db.String(80), nullable=False)
	message = db.Column(db.Text, nullable=True)
 
def PlayerLog(ip:str,player:str, message:str):
	db_log = Logs(date=datetime.now().strftime("%Y-%m-%d"), time=datetime.now().strftime("%H:%M:%S"), player=player, ip=ip, message=message)
	db.session.add(db_log)
	db.session.commit()
 
def IPFromRequest(request:Request):
	ip = request.remote_addr
	if request.headers.getlist("X-Forwarded-For"):
		ip = request.headers.getlist("X-Forwarded-For")[0]
	return ip

class Player(db.Model):
	username = db.Column(db.String(80), primary_key=True, unique=True, nullable=False)
	game = db.Column(db.Text, nullable=True)
	multiplayer_name = db.Column(db.String(128), nullable=True)
	icon = db.Column(db.String(128), nullable=True)
	deck = db.Column(db.Text, nullable=True)
	deck_rank = db.Column(db.String(16), nullable=True)
	landscapes = db.Column(db.Text, nullable=True)
	helper_creature = db.Column(db.Text, nullable=True)
	leader = db.Column(db.String(128), nullable=True)
	leader_level = db.Column(db.Integer, nullable=True)
	allyboxspace = db.Column(db.Integer, nullable=True)
	level = db.Column(db.Integer, nullable=True)
	friends = db.Column(db.Text, nullable=True, default="[]")
	friend_requests = db.Column(db.Text, nullable=True, default="[]")
	last_online = db.Column(db.Integer, nullable=True, default=lambda: int(time.time()))
	helpcount = db.Column(db.Integer, nullable=True, default=0)
	anonymoushelpcount = db.Column(db.Integer, nullable=True, default=0)
	devicename = db.Column(db.String(128), nullable=True)
 
	def as_dict(self):
		return {c.name: getattr(self, c.name) for c in self.__table__.columns}

@app.route("/")
def Index():
	return "200 App server running"

@app.route("/persist/static/manifest.json")
def Manifest():
	with open("data/persist/manifest.json", "r") as f:
		return f.read()

#works in v1.18.0+
@app.route("/persist/static/blueprints", methods=['GET'])
def Blueprints():
	data = []
	for root, dirs, files in os.walk("data/persist/blueprints"):
		for file in sorted(files):
			if not file.endswith(".json"):
				continue
			with open(os.path.join(root, file), "r", encoding="utf-8") as f:
				content = f.read()
			data.append({
				"name": file.replace(".json", ""),
				"data": content
			})
	return jsonify(data)

@app.route("/persist/static/blueprints/<path:filename>", methods=['GET'])
def BlueprintFile(filename):
	if not filename.endswith(".json"):
		filename = filename + ".json"
	return send_from_directory("data/persist/blueprints", filename)

@app.route("/persist/messages_received_ids")
def PersistMessagesReceivedIDs():
	if not os.path.exists("data/persist/messages_received_ids.json"):
		return jsonify([])
	return send_from_directory(directory="", path="data/persist/messages_received_ids.json", as_attachment=True, download_name="messages_received_ids.json")
	
@app.route("/persist/messages_get/<string:message>")
def PersistMessagesGet(message):
    #check if message exists
	if not os.path.exists(f"data/persist/messages/{message}.json"):
		return make_response("Message not found!", 404)
	return send_from_directory(directory="", path=f"data/persist/messages/{message}.json", as_attachment=True, download_name=f"{message}.json")

@app.route("/time/")
def Time():
	data = {
		"data": {
			"server_time": f"{datetime.utcnow().strftime('%a, %d %b %Y %H:%M:%S GMT')}",
		}
	}
	return jsonify(data)

@app.route("/account/preAuth/")
def AccountPreAuth():
	data = {
		"data": {
			"nonce": os.urandom(32).hex()
		}
	}
	return jsonify(data)

@app.route("/account/gcAuth/", methods=['POST'])
def AccountGCAuth():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	if InvalidUsername(clientData["player_id"]):
		return make_response("Invalid Username!", 400)

	if IsUserBanned(clientData["player_id"], IPFromRequest(request)):
		return make_response("User is banned!", 400)
 
	#Create user if it doesn't exist
	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
 
	isplayernew = False
 
	if db_user is None:
		db_user = Player(username=clientData["player_id"])
		db.session.add(db_user)
		db.session.commit()
		isplayernew = True
		PlayerLog(ip=IPFromRequest(request), player=clientData["player_id"], message="Created new player")
     

	data = {
		"data": {
			"user_id": clientData["player_id"],
			"is_new": isplayernew
		}
	}
	return data

@app.route("/persist/getcc/")
def GetCountryCode():
	data = {
		"ip": request.headers.get("X-Forwarded-For", request.remote_addr),
		"country_code": "US"
	}
	return jsonify(data)

@app.route("/multiplayer/new_player/", methods=['POST'])
def MultiplayerNewPlayer():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	#Make sure username is valid
	if InvalidUsername(clientData["name"]):
		return make_response("Invalid username!", 400)

	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
	if db_user is None:
		return make_response("No player found!", 404)

	db_user.multiplayer_name = clientData["name"]
	db_user.icon = clientData["icon"]
	db_user.deck_rank = clientData["deck_rank"]
	db_user.landscapes = clientData["landscapes"]
	db_user.helper_creature = clientData["helper_creature"]
	db_user.leader = clientData["leader"]
	db_user.leader_level = clientData["leader_level"]
	db_user.allyboxspace = clientData["allyboxspace"]
	db_user.level = clientData["level"]
	db.session.commit()
 
	PlayerLog(IPFromRequest(request), clientData["player_id"], f"Set Multiplayer name to {clientData['name']}\nSet Deck Rank to {clientData['deck_rank']}\nSet Landscapes to {clientData['landscapes']}\nSet Helper Creature to {clientData['helper_creature']}\nSet Leader to {clientData['leader']}\nSet Leader Level to {clientData['leader_level']}\nSet Allyboxspace to {clientData['allyboxspace']}\nSet Level to {clientData['level']}")
 
	return jsonify({
		"success": True,
		"data": {
			"name": clientData["name"],
			"icon": clientData["icon"],
			"leader": clientData["leader"],
			"level": str(clientData["leader_level"]),
			"trophies": "0" #Unused
		}
	})	

@app.route("/multiplayer/update_deck_name/", methods=['POST'])
def MultiplayerUpdateDeckName():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}

	if InvalidUsername(clientData["name"]):
		return make_response("Invalid username!", 400)

	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
	if db_user is None:
		return make_response("No player found!", 404)

	db_user.deck_rank = clientData["deck_rank"]
	db_user.landscapes = clientData["landscapes"]
	db_user.helper_creature = clientData["helper_creature"]
	db_user.leader = clientData["leader"]
 
	#if this is a fresh account and user is attempting to set leader level to a high number, ban user
	if db_user.leader_level is None and int(clientData["leader_level"]) > 5:
		DiscordWebhookMessage(f"{clientData['player_id']} attempted to set leader level to a {clientData['leader_level']} on a fresh account! IP: " + IPFromRequest(request))
		SystemBan(clientData["player_id"])
	elif db_user.leader_level is not None and int(clientData["leader_level"]) > int(db_user.leader_level) + 10: #Make sure leader level is incremented by more than 10, if not, ban user
		DiscordWebhookMessage(f"{clientData['player_id']} attempted to set leader level to {clientData['leader_level']} when it was set to {db_user.leader_level}! IP: " + IPFromRequest(request))
		SystemBan(clientData["player_id"])
 
	db_user.leader_level = clientData["leader_level"]
	db_user.allyboxspace = clientData["allyboxspace"]
 
	db.session.commit()
 
	PlayerLog(IPFromRequest(request), clientData["player_id"], f"Set Deck Rank to {clientData['deck_rank']}\nSet Landscapes to {clientData['landscapes']}\nSet Helper Creature to {clientData['helper_creature']}\nSet Leader to {clientData['leader']}\nSet Leader Level to {clientData['leader_level']}\nSet Allyboxspace to {clientData['allyboxspace']}")
 
	return jsonify({
		"success": True
	})
 
def get_hash_string(source_value, key):
	hmac_sha256 = hmac.new(key.encode('utf-8'), source_value.encode('utf-8'), hashlib.sha256)
	return hmac_sha256.hexdigest()

@app.route("/persist/user_action2/", methods=['POST'])
def UserAction2():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	if IsUserBanned(clientData["player_id"], IPFromRequest(request)):
		return make_response("User is banned!", 400)
	
	UpdateLastOnline(clientData["player_id"])
 
	#Check if an event was sent
	if "evt" in clientData or "fr" in clientData or "pd" in clientData or "cu" in clientData:
		db_user = Player.query.filter_by(username=clientData["player_id"]).first()
		if db_user is None:
			return make_response("No player found!", 404)
		
		PaidHardCurrency = int(clientData.get("pd", 0))
		FreeHardCurrency = int(clientData.get("fr", 0))
		CustomCurrency = int(clientData.get("cu", 0))
		dp = int(clientData.get("dp", 0))
		df = int(clientData.get("df", 0))
		dc = int(clientData.get("dc", 0))
		misc = int(clientData.get("misc", 0))
  
		final_paid = max(0, PaidHardCurrency + dp)
		final_free = max(0, FreeHardCurrency + df)
		final_custom = max(0, CustomCurrency + dc)

		PlayerLog(
			IPFromRequest(request),
			clientData["player_id"],
			f"User Action: {clientData.get('evt', '')}\nPaid: {PaidHardCurrency} ({dp:+d}) -> {final_paid}\nFree: {FreeHardCurrency} ({df:+d}) -> {final_free}\nCustom: {CustomCurrency} ({dc:+d}) -> {final_custom}"
		)
  
		if dc != 0 or misc != 0:
			key = "5424493204pemhi3148ifmanseu4iksdf4_4" + clientData["player_id"] + str(misc)
		else:
			key = "5424498w34tiowhtgoae0tu4iksdf4_4" + clientData["player_id"] + "650"
		handle = get_hash_string(clientData["player_id"], key)

		payload = json.dumps({
			"fields": {
				"level1": final_paid,
				"level2": final_free,
				"level3": final_custom,
				"handle": handle,
			}
		})
		data = {
			"success": True,
			"data": payload,
		}
	else:
		data = {
			"success": True,
		}
	
	return jsonify(data) 

def InvalidUsername(username):
	username = username.lower()
	for char in badcharaters:
		if char in username:
			return True
	if username == 'ua' or username == 'guest':
		return True
	return False

def IsUserBanned(username, ip=None):
	#check if user is in banlist
	db_user = Bans.query.filter_by(username=username).first()
	if db_user is not None:
		return True

	if ip is None:
		return False

	#check if ip is in banlist
	db_ip = Bans.query.filter_by(username=ip).first()
	if db_ip is not None:
		return True
	
	return False

@app.route("/persist/game", methods=['GET', 'PUT'])
@app.route("/persist/<string:path_player_id>/game", methods=['GET', 'PUT'])
def PersistGame(path_player_id=None):
 
	username = request.headers.get("Player-Id") or path_player_id
	if not username:
		DiscordWebhookMessage("User attempted to access game without Player-Id header. IP: " + IPFromRequest(request))
		abort(404)
 
	#verify headers
	if request.headers.get("Age") is None:
		DiscordWebhookMessage(username +" attempted to access game without Age header. IP: " + IPFromRequest(request))
		abort(404)
	if request.headers.get("User-Agent") != "Innertube Explorer v0.1":
		DiscordWebhookMessage(username +" attempted to access game without User-Agent header. IP: " + IPFromRequest(request))
		abort(404)
	if request.headers.get("Platform") is None:
		DiscordWebhookMessage(username +" attempted to access game without Platform header. IP: " + IPFromRequest(request))
		abort(404)
	if request.headers.get("Version") is None:
		DiscordWebhookMessage(username +" attempted to access game without Version header. IP: " + IPFromRequest(request))
		abort(404)
	if request.method == 'PUT':
		if request.headers.get("X-Nick-Description") is None:
			DiscordWebhookMessage(username +" attempted to access game without X-Nick-Description header. IP: " + IPFromRequest(request))
			abort(404)
  
	if InvalidUsername(username):
		return make_response("Invalid Username!", 400)
	if IsUserBanned(username, IPFromRequest(request)):
		return make_response("No game found!", 404)

	#Device name check
	if request.method == 'PUT':
		DeviceNameUser = Player.query.filter_by(username=username).first()
		if DeviceNameUser is None:
			return make_response("No game found!", 404)
		devicename = request.headers["X-Nick-Description"]

		#check if player's devicename is empty, if so, set it to X-Nick-Description
		if DeviceNameUser.devicename is None or DeviceNameUser.devicename == b"" or DeviceNameUser.devicename == "":
			DeviceNameUser.devicename = devicename
			db.session.commit()

		#check if player's devicename is the same as X-Nick-Description, if not, return error
		if DeviceNameUser.devicename != devicename:
			DiscordWebhookMessage(username + " attempted to access game with wrong device name. Device name: '" + devicename + "'. IP: " + IPFromRequest(request))
			return make_response("Invalid Username!", 400)
	
	UpdateLastOnline(username)
	starter_cfg = LoadStarterConfig()
 
	#check if user is PVP banned (only auto-ban if enabled in starter config)
	if starter_cfg.get("auto_ban_pvp_hack", False):
		pvp_ban_db_user = Player.query.filter_by(username=username).first()
		if pvp_ban_db_user is not None:
			try:
				game = DecryptGameData(pvp_ban_db_user.game)
				if game is not None:
					if int(game.get("Zxcvbnm", 0)) == 1:
						DiscordWebhookMessage(username +" attempted to access game while PVP banned. IP: " + IPFromRequest(request))
						SystemBan(username)
						return make_response("User is banned!", 400)
			except Exception as e:
				Log("persist", "Error while checking if user is PVP banned: " + str(e))
	
	if request.method == 'GET':
		db_user = Player.query.filter_by(username=username).first()
		if db_user is None:
			return make_response("No game found!", 404)
		if db_user.game is None or db_user.game == b"" or db_user.game == b" " or db_user.game == "" or db_user.game == " ":
			if starter_cfg.get("enabled", True):
				starter_blob = BuildStarterSave(username, starter_cfg)
				db_user.game = starter_blob
				db.session.commit()
				PlayerLog(
					IPFromRequest(request),
					username,
					f"Generated starter save (Gems={starter_cfg['gems']}, Wishbones={starter_cfg['wishbones']}, Gold={starter_cfg['gold']}, CraftCoins={starter_cfg['craft_coins']})"
				)
				return make_response(starter_blob, 200)
			return make_response("No game found!", 404)
		return make_response(db_user.game, 200)

	if request.method == 'PUT':
		data = request.data

		#check if data is encrypted
		if not data.startswith(b"username=") or data.startswith(b"{"):
			DiscordWebhookMessage(username +" attempted to put game data without encryption. IP: " + IPFromRequest(request) + ". Data: " + data.decode("utf-8", errors="replace")[:50])
		
		db_user = Player.query.filter_by(username=username).first()
		if db_user is None:
			return make_response("No game found!", 404)
		db_user.game = data.decode("utf-8", errors="replace")
		db.session.commit()
		return make_response("OK", 200)


def UpdateLastOnline(player_id):
	user = Player.query.filter_by(username=player_id).first()
	if user is None:
		return None
	user.last_online = int(time.time())
	db.session.commit()

def AllyBoxSpaceNotExceeded(player_id):
	user = Player.query.filter_by(username=player_id).first()
	if user is None:
		return None

	#count number of friends
	friends = json.loads(user.friends)
 
	friends_count = 0
 
	for friend in friends:
		#check if user is banned
		if IsUserBanned(friend):
			continue
		friend_user = Player.query.filter_by(username=friend).first()
		if friend_user is None:
			continue

		friends_count += 1
	
	return friends_count < user.allyboxspace

@app.route("/persist/friends/<string:player_id>")
def PersistFriends(player_id):
	UpdateLastOnline(player_id)
	db_user = Player.query.filter_by(username=player_id).first()
 
	if db_user is None:
		return make_response("No player found!", 404)

	data = []
 
	player_friends = json.loads(db_user.friends)
 
	for friend in player_friends:
		#check if user is banned
		if IsUserBanned(friend):
			continue
		friend_user = Player.query.filter_by(username=friend).first()
		allyinfo = GetAllyInfo(friend, True)
		if allyinfo is not None:
			data.append(allyinfo)
 
	return jsonify(data)

@app.route("/persist/friends_find_candidatesDW/", methods=['POST'])
def PersistFriendsFindCandidates():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
 
	if db_user is None:
		return make_response("No player found!", 404)

	data = []
 
	player_friends = json.loads(db_user.friends)
 
	for friend in player_friends:
		#check if user is banned
		if IsUserBanned(friend):
			continue
		friend_user = Player.query.filter_by(username=friend).first()
		#add ally if the level is withen clientData["level"]
		allyinfo = GetAllyInfo(friend, True)
		if allyinfo is not None:
			data.append(allyinfo)
		
	#Add explorers
	strangers = Player.query.filter(
		Player.username != clientData["player_id"],  # not the player
		Player.username.notin_(player_friends),  # not a friend
		Player.helper_creature != None,  # has a helper creature
		Player.leader_level.between(db_user.leader_level - int(clientData["level"]), db_user.leader_level + int(clientData["level"]))  # level is within clientData["level"]
	).order_by(func.random()).limit(3).all()
 
	for stranger in strangers:
		if IsUserBanned(stranger.username):
			continue

		allyinfo = GetAllyInfo(stranger.username, False)
		if allyinfo is not None:
			data.append(allyinfo)
	
	#randomize list
	data = random.sample(data, len(data))
  
	data2 = {
		"success": True,
		"data": json.dumps(data)
	}
	return jsonify(data2)

@app.route("/persist/friends_use_friendDW/", methods=['POST'])
def PersistFriendsUseFriend():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
 
	db_ally = Player.query.filter_by(username=clientData["friendid"]).first()

	if db_ally is None:
		return make_response("No player found!", 500)

	db_ally.helpcount = int(db_ally.helpcount) + 1
	db.session.commit()
 
	data = {
		"success": True,
	}
	return jsonify(data)

@app.route("/persist/friends_use_playerDW/", methods=['POST'])
def PersistFriendsUsePlayer():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
 
	db_stranger = Player.query.filter_by(username=clientData["userid"]).first()
	if db_stranger is None:
		return make_response("No player found!", 404)

	db_stranger.anonymoushelpcount = int(db_stranger.anonymoushelpcount) + 1
	db.session.commit()
 
	data = {
		"success": True,
	}
	return jsonify(data)

@app.route("/persist/friends_request_withmyinfoDW/", methods=['POST'])
def PersistFriendsRequestWithMyInfo():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	UpdateLastOnline(clientData["player_id"])
	
	try:
		invite_user = Player.query.filter_by(username=clientData["invite_id"].replace("_", "-")).first()
	except:
		return make_response("No player found!", 400)
	if invite_user is None:
		return make_response("No player found!", 400)

	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
	if db_user is None:
		return make_response("No player found!", 400)


	inviteuserfr = json.loads(invite_user.friend_requests)

	#Player ally check
	allycheck = AllyBoxSpaceNotExceeded(clientData["player_id"])
	if allycheck == False:
		return jsonify({
			"success": True,
			"info": "exceed me"
		})
  
	#friend ally check
	friendallycheck = AllyBoxSpaceNotExceeded(clientData["invite_id"].replace("_", "-"))
	if friendallycheck == False:
		return jsonify({
			"success": True,
			"info": "exceed"
		})
 
	#check if player already sent a request
	if clientData["player_id"] not in invite_user.friend_requests:
		inviteuserfr.append(clientData["player_id"])
		invite_user.friend_requests = json.dumps(inviteuserfr)
		db.session.commit()
		return jsonify({
			"success": True
		})
	else:
		return jsonify({
			"success": True,
			"info": "duplicate"
		})
  
def GetAllyInfo(player_id: str, isally: bool):
	db_user = Player.query.filter_by(username=player_id).first()
	if db_user is None:
		return None
	if db_user.multiplayer_name is None:
		return None
	data = {
		"fields": {
			"user_id": db_user.username,
			"name": db_user.multiplayer_name,
			"icon": db_user.icon,
			"rankxp": db_user.leader_level,
			"helpcount": db_user.helpcount if db_user.helpcount is not None else "0",
			"anonymoushelpcount": db_user.anonymoushelpcount if db_user.anonymoushelpcount is not None else "0",
			"helpercreatureid": db_user.leader,
			"helpercreature": db_user.helper_creature,
			"landscapes": db_user.landscapes,
			"ally": "1" if isally else "0",
			"sincelastactivedate": str(int(time.time()) - db_user.last_online)	
		}
	}
	return data

@app.route("/persist/friends_all_requests_received/<string:player_id>", methods=['GET'])
def PersistFriendsAllRequestsReceived(player_id):
	db_user = Player.query.filter_by(username=player_id).first()
	if db_user is None:
		return make_response("No player found!", 400)

	data = []
 
	playerfriendrequests = json.loads(db_user.friend_requests)
 
	for friendrequest in playerfriendrequests:
		allyinfo = GetAllyInfo(friendrequest, False)
		if allyinfo is not None:
			data.append(allyinfo)
 
	return jsonify(data)

@app.route("/persist/friends_deny_request/<string:player_id>/<string:invite_id>", methods=['GET'])
def PersistFriendsDenyRequest(player_id, invite_id):
	db_user = Player.query.filter_by(username=player_id).first()
	if db_user is None:
		return make_response("No player found!", 400)

	UpdateLastOnline(player_id)	
 
	#remove friend request
	player_requests = json.loads(db_user.friend_requests)
	player_requests.remove(invite_id)
	db_user.friend_requests = json.dumps(player_requests)
 
	db.session.commit()
	return jsonify({
		"success": True
	})
 
@app.route("/persist/friends_confirm_request_withmyinfoDW/", methods=['POST'])
def PersistFriendsConfirmRequestWithMyInfo():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	UpdateLastOnline(clientData["player_id"])
 
	db_user = Player.query.filter_by(username=clientData["player_id"]).first()
	if db_user is None:
		return make_response("No player found!", 400)

	#Player ally check
	allycheck = AllyBoxSpaceNotExceeded(clientData["player_id"])
	if allycheck == False:
		return jsonify({
			"success": True,
			"info": "exceed me"
		})
  
	#friend ally check
	friendallycheck = AllyBoxSpaceNotExceeded(clientData["invite_id"])
	if friendallycheck == False:
		return jsonify({
			"success": True,
			"info": "exceed"
		})

	#remove friend request
	player_requests = json.loads(db_user.friend_requests)
	player_requests.remove(clientData["invite_id"])
	db_user.friend_requests = json.dumps(player_requests)
 
	#add friend
	player_friends = json.loads(db_user.friends)
	player_friends.append(clientData["invite_id"])
	db_user.friends = json.dumps(player_friends)
 
	#add self to friend's friend list
	friend_user = Player.query.filter_by(username=clientData["invite_id"]).first()
 
	if friend_user is None:
		return make_response("No player found!", 400)

	friend_friends = json.loads(friend_user.friends)
	friend_friends.append(clientData["player_id"])
	friend_user.friends = json.dumps(friend_friends)
 
	db.session.commit()
 
	return jsonify({
		"success": True
	})
 
@app.route("/persist/friends_remove/<string:player_id>/<string:invite_id>", methods=['GET'])
def PersistFriendsRemove(player_id, invite_id):
	db_user = Player.query.filter_by(username=player_id).first()
	if db_user is None:
		return make_response("No player found!", 400)

	#remove friend
	player_friends = json.loads(db_user.friends)
	player_friends.remove(invite_id)
	db_user.friends = json.dumps(player_friends)
 
	#remove self from friend
	friend_user = Player.query.filter_by(username=invite_id).first()
 
	if friend_user is None:
		return make_response("No player found!", 400)

	friend_friends = json.loads(friend_user.friends)
	friend_friends.remove(player_id)
	friend_user.friends = json.dumps(friend_friends)
	
	db.session.commit()
 
	return jsonify({
		"success": True
	})

@app.route("/analytics/upsight", methods=['POST'])
def AnalyticsUpsight():
	headers = request.headers

	if headers.get("Player-Id") is None or headers.get("Event-Type") is None or headers.get("Event-Action") is None:
		return make_response("Bad request!", 400)

	message = request.get_data().decode('utf-8')
	if message == "null":
		message = None

	newAnalytics = UpsightLogs(
		player_id=headers.get("Player-Id"),
		time=int(time.time()),
		event=headers.get("Event-Type"),
		action=headers.get("Event-Action"),
		message=message
	)
	db.session.add(newAnalytics)
	db.session.commit()
 
	if headers.get("Event-Action") == "detector":
		DiscordWebhookMessage(headers.get("Player-Id") + " triggered ACTk Anti-Cheat. Data:" + message)
		SystemBan(headers.get("Player-Id"))
 
	return make_response("OK", 200)

@app.route("/analytics/pvpmatch", methods=['POST'])
def AnalyticsPVPMatch():
	headers = request.headers

	if headers.get("Player-Id") is None:
		return make_response("Bad request!", 400)

	message = request.get_data().decode('utf-8')
	if message == "null":
		message = None
 
	#write to file
	os.makedirs("data/persist/pvpmatches", exist_ok=True)
 
	with open("data/persist/pvpmatches/" + headers.get("Player-Id", "unknown") +"_"+ headers.get("Match-Id", "unknown") + ".json", "w") as outfile:
		message = json.loads(message)
		json.dump(message, outfile, indent=4)
 
	return make_response("OK", 200)

@app.route("/dw_leaderboard/fetchentries/", methods=['POST'])
def LeaderboardFetchEntries():
	clientData = parse_qs(request.get_data().decode('utf-8'))
	clientData = {k: v[0] if len(v) == 1 else v for k, v in clientData.items()}
 
	#go through each players save and sort by ammount of wins
	allplayers = Player.query.all()
 
	leaderboard = []
 
	for player in allplayers:
		if player.multiplayer_name is None or player.multiplayer_name == b"" or player.multiplayer_name == b" ":
			continue
		if player.leader_level < 10:
			continue
		#check if player has been on in the past 31 days
		if time.time() - player.last_online > 60 * 60 * 24 * 31:
			continue

		playerwins = 0
		try:
			playerwins = GetPlayerWins(player.username)
		except Exception:
			continue
  
		if playerwins is None or playerwins == 0:
			continue
		leaderboard.append({
			"playerid": player.username,
			"playername": player.multiplayer_name,
			"score": int(playerwins)
		})
 
	#sort leaderboard by score
	leaderboard = sorted(leaderboard, key=lambda k: k['score'], reverse=True)
 
	leaderboard = leaderboard[:50]
	
	#set "ranking" based on position in leaderboard
	for i in range(len(leaderboard)):
		leaderboard[i]["ranking"] = int(i+1)
 
	return jsonify({
		"success": True,
		"data" : f"{json.dumps(leaderboard)}"
	})
 
def GetPlayerWins(player_id):
	db_user = Player.query.filter_by(username=player_id).first()
	if db_user is None:
		return None

	if db_user.game is None or db_user.game == b"" or db_user.game == b" ":
		return None

	#check if player is game banned
	if IsUserBanned(player_id):
		return None

	#decrypt game
	try:
		game = DecryptGameData(db_user.game)
	except Exception:
		return None

	#check if user is PVP banned
	if game.get("Zxcvbnm"):
		return None

	#which season is it?
	currentSeason = ""
	with open('data/persist/blueprints/db_PVPSeasons.json') as f:
		seasons = json.load(f)
		seasons = list(filter(lambda x: "EndDate" in x, seasons))
		#find the current season
		for season in seasons:
			#convert enddate to unix time
			if int(time.time()) < datetime.strptime(season["EndDate"], "%m/%d/%Y").timestamp():
				currentSeason = season["Season"]
				break
		#if the time is after enddate, use the last season
		if currentSeason == "":
			currentSeason = seasons[-1]["Season"]
   
	if game.get("ActivePvpSeason") != currentSeason:
		return None

	if int(game.get("PvpPlayed", 0)) == 0:
		return None

	#count up wins
	#for each youWon: true in each battle history, add 1
	wins = 0
	for battle in game.get("BattleHistory", []):
		if battle.get("youWon") == True and battle.get("season") == currentSeason:
			wins += 1
	return wins

def run_scheduler():
    # Run backup every 4 hours
    schedule.every(4).hours.do(Backup)
    
    while True:
        try:
            schedule.run_pending()
        except Exception as e:
            Log("server", f"Scheduler error: {e}")
        time.sleep(1)
	
def Log(category, message):
	os.makedirs("data/persist/logs", exist_ok=True)
	date = datetime.now().strftime("%Y-%m-%d")
	time_str = datetime.now().strftime("%H:%M:%S")
	with open("data/persist/logs/" + date + ".txt", "a", encoding="utf-8") as f:
		log = f"{time_str} - [{category.upper()}] - {message} \n"
		f.write(log)

def InitializeServer():
	os.makedirs("data/persist", exist_ok=True)
	os.makedirs("instance", exist_ok=True)
	if not os.path.exists("data/persist/version.txt"):
		with open("data/persist/version.txt", "w") as f:
			f.write("1.0.0")
	if not os.path.exists("data/persist/android_version.txt"):
		with open("data/persist/android_version.txt", "w") as f:
			f.write("1.0.0")
	with app.app_context():
		db.create_all()
		LoadStarterConfig()
		EnsureDefaultAdmin()

InitializeServer()

if not _env_bool("DISABLE_BACKUP_SCHEDULER", False):
	if not args.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
		scheduler_thread = threading.Thread(target=run_scheduler, daemon=True)
		scheduler_thread.start()

if __name__ == '__main__':
	Log("server", f"Starting server on {args.host}:{args.port}...")
	app.run(host=args.host, debug=args.debug, port=args.port)