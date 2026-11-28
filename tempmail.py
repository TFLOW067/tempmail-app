#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TEMPMAIL - application autonome, lancement local ou hébergement Python.

Les hôtes peuvent définir PORT, HOST=0.0.0.0 et TEMPMAIL_DB_PATH.
SMTP externe : TEMPMAIL_SMTP_HOST, TEMPMAIL_SMTP_PORT, TEMPMAIL_SMTP_USERNAME,
TEMPMAIL_SMTP_PASSWORD et TEMPMAIL_SMTP_FROM. Lien Discord facultatif : TEMPMAIL_DISCORD_URL.
"""

import base64
import binascii
import email.message
import email.utils
import hashlib
import hmac
import html
import json
import os
import random
import re
import secrets
import socket
import sqlite3
import smtplib
import ssl
import string
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BUILD = "20"
FREE_MAILBOX_LIMIT = 5
PREMIUM_MAILBOX_LIMIT = 20
MAX_VOICE_NOTE_BYTES = 5 * 1024 * 1024
MAX_VOICE_NOTES_PER_HOUR = 20
MAX_CHAT_GIF_BYTES = 4 * 1024 * 1024
MAX_CHAT_GIFS_PER_HOUR = 20
CHAT_REACTIONS = ("❤️", "😂", "👍", "🔥", "👏", "😍")
PORT_FROM_ENV = bool(os.environ.get("PORT"))
HOST = os.environ.get("HOST") or ("0.0.0.0" if PORT_FROM_ENV else "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))

# En mode .exe (PyInstaller), les fichiers intégrés sont dans _MEIPASS mais la
# base de données doit rester à côté de l'exécutable pour survivre aux redémarrages.
FROZEN = getattr(sys, "frozen", False)
BUNDLE_DIR = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
APP_DIR = (os.path.dirname(os.path.abspath(sys.executable)) if FROZEN
           else os.path.dirname(os.path.abspath(__file__)))


def resource_path(name):
    """Chemin d'une ressource embarquée (index.html, icône, ...)."""
    return os.path.join(BUNDLE_DIR, name)


DB = os.path.abspath(os.environ.get(
    "TEMPMAIL_DB_PATH",
    os.path.join(APP_DIR, "tempmail.db")
))
DB_DIR = os.path.dirname(DB)
if DB_DIR:
    os.makedirs(DB_DIR, exist_ok=True)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
TM = "https://api.mail.tm"
GW = "https://api.mail.gw"
DM = "https://dropmail.me/api/graphql/WEB"
GM = "https://api.guerrillamail.com/ajax.php"
TP = "https://tempmail.plus/api/mails"

E = lambda s: html.escape(str(s or ""), quote=True)


def configured_ice_servers():
    raw = os.environ.get("TEMPMAIL_ICE_SERVERS", "").strip()
    if not raw:
        return []
    try:
        servers = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("TEMPMAIL_ICE_SERVERS doit contenir une liste JSON valide.") from error
    if not isinstance(servers, list) or len(servers) > 8:
        raise RuntimeError("TEMPMAIL_ICE_SERVERS doit contenir au maximum 8 serveurs.")
    for server in servers:
        if not isinstance(server, dict):
            raise RuntimeError("Chaque serveur ICE doit être un objet JSON.")
        urls = server.get("urls")
        urls = urls if isinstance(urls, list) else [urls]
        if not urls or any(
                not isinstance(url, str)
                or not url.startswith(("stun:", "stuns:", "turn:", "turns:"))
                for url in urls):
            raise RuntimeError("Chaque serveur ICE doit utiliser une URL STUN ou TURN.")
        for key in ("username", "credential"):
            if key in server and not isinstance(server[key], str):
                raise RuntimeError("Les identifiants ICE doivent être des chaînes.")
    return servers


ICE_SERVERS = configured_ice_servers()


class Fail(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def call(method, url, payload=None, token=None):
    data = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("User-Agent", UA)
    r.add_header("Accept", "application/json, text/plain, */*")
    if "dropmail" in url:
        r.add_header("Origin", "https://dropmail.me")
        r.add_header("Referer", "https://dropmail.me/")
    if data:
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=25) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        detail = "requête refusée"
        try:
            j = json.loads(body)
            detail = j.get("hydra:description") or j.get("detail") or j.get("message") or detail
            if isinstance(j.get("errors"), list) and j["errors"]:
                detail = str(j["errors"][0].get("message", detail))
        except Exception:
            pass
        retry_after = None
        try:
            retry_after = int(e.headers.get("Retry-After"))
        except (AttributeError, TypeError, ValueError):
            pass
        raise Fail("HTTP %d : %s" % (e.code, detail), e.code, retry_after) from e
    except Exception:
        raise Fail("reseau injoignable")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except Exception:
        raise Fail("reponse illisible")


class Base:
    name = "?"
    label = "?"
    fallback = ()

    def domains(self):
        return list(self.fallback)

    def create(self, address, password):
        return "", "", address

    def ids(self, acc):
        return []

    def fetch(self, acc, uid):
        raise Fail("absent")

    def delete(self, acc, uid):
        pass

    def drop(self, acc):
        pass

    def site(self):
        return None


class Rest(Base):
    def __init__(self, name, label, base, fallback):
        self.name, self.label, self.base, self.fallback = name, label, base, fallback

    def domains(self):
        try:
            data = call("GET", self.base + "/domains")
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                items = data.get("hydra:member") or data.get("member") or []
            else:
                items = []
            if isinstance(items, dict):
                items = list(items.values())
            out = []
            for d in items:
                if not isinstance(d, dict) or d.get("isPrivate") is True or d.get("isActive") is False:
                    continue
                if d.get("domain"):
                    out.append(d["domain"])
            if out:
                return out
        except Fail:
            pass
        return list(self.fallback)

    def login(self, address, password):
        last = None
        for wait in (1.2, 2.4, 4.0):
            time.sleep(wait)
            try:
                return call("POST", self.base + "/token", {"address": address, "password": password})
            except Fail as e:
                if e.status == 429:
                    raise
                last = e
        raise last or Fail("connexion refusee")

    def create(self, address, password):
        try:
            call("POST", self.base + "/accounts", {"address": address, "password": password})
        except Fail as e:
            low = str(e).lower()
            if not any(k in low for k in ("exist", "already", "deja")):
                raise
        tok = self.login(address, password)
        return tok.get("token"), tok.get("id"), address

    def ids(self, acc):
        data = call("GET", self.base + "/messages?page=1", token=acc["token"])
        items = data.get("hydra:member") or data.get("messages") or []
        return [m["id"] for m in items if isinstance(m, dict) and m.get("id")]

    def fetch(self, acc, uid):
        m = call("GET", self.base + "/messages/" + uid, token=acc["token"])
        s = m.get("from") or {}
        h = m.get("html")
        if isinstance(h, list):
            h = "".join(h)
        atts = [{"filename": a.get("filename"), "size": a.get("size", 0),
                 "url": self.base + (a.get("downloadUrl") or "")}
                for a in (m.get("attachments") or [])]
        return {"sender": s.get("name") or s.get("address") or "?", "addr": s.get("address") or "",
                "subject": m.get("subject") or "(sans objet)", "text": m.get("text") or "",
                "html": h or "", "atts": atts, "date": m.get("createdAt") or ""}

    def delete(self, acc, uid):
        call("DELETE", self.base + "/messages/" + uid, token=acc["token"])

    def drop(self, acc):
        if acc.get("uid"):
            try:
                call("DELETE", self.base + "/accounts/" + acc["uid"], token=acc["token"])
            except Fail:
                pass

    def site(self):
        return self.base.replace("api.", "")


class TempPlus(Base):
    name, label = "tempmail.plus", "tempmail.plus"
    fallback = ("mailto.plus", "fexbox.org", "fexpost.com")

    def ids(self, acc):
        d = call("GET", TP + "?email=" + urllib.parse.quote(acc["address"]) + "&limit=25")
        return [str(m["mail_id"]) for m in (d.get("mail_list") or []) if m.get("mail_id") is not None]

    def fetch(self, acc, uid):
        d = call("GET", TP + "/" + uid + "?email=" + urllib.parse.quote(acc["address"]))
        atts = [{"filename": a.get("filename") or a.get("name"), "size": a.get("size", 0),
                 "url": a.get("url") or ""} for a in (d.get("attachments") or [])]
        return {"sender": d.get("from_mail") or "?", "addr": d.get("from_mail") or "",
                "subject": d.get("subject") or "(sans objet)",
                "text": d.get("text") or d.get("body") or "", "html": d.get("html") or "",
                "atts": atts, "date": time.strftime("%d/%m/%Y %H:%M",
                                                    time.localtime(d.get("time") or time.time()))}

    def delete(self, acc, uid):
        try:
            call("DELETE", TP + "/" + uid + "?email=" + urllib.parse.quote(acc["address"]))
        except Fail:
            pass

    def site(self):
        return "https://tempmail.plus/fr/"


class Guerrilla(Base):
    name, label = "guerrilla", "guerrilla mail"
    fallback = ("sharklasers.com", "guerrillamail.com", "grr.la", "spam4.me")

    def _c(self, q):
        return call("GET", GM + "?lang=fr&site=guerrillamailblock&" + q)

    def create(self, address, password):
        d = self._c("f=set_email_user&email_user=" + urllib.parse.quote(address.split("@")[0]))
        return d.get("sid_token", ""), "", d.get("email_addr") or address

    def ids(self, acc):
        d = self._c("f=check_email&seq=0&sid_token=" + urllib.parse.quote(acc["token"]))
        return [str(m["mail_id"]) for m in (d.get("list") or []) if m.get("mail_id") is not None]

    def fetch(self, acc, uid):
        d = self._c("f=fetch_email&email_id=%s&sid_token=%s" % (uid, urllib.parse.quote(acc["token"])))
        return {"sender": d.get("mail_from") or "?", "addr": d.get("mail_from") or "",
                "subject": d.get("mail_subject") or "(sans objet)",
                "text": d.get("mail_excerpt") or "", "html": d.get("mail_body") or "",
                "atts": [], "date": time.strftime("%d/%m/%Y %H:%M",
                                                  time.localtime(int(d.get("mail_timestamp") or time.time())))}

    def delete(self, acc, uid):
        try:
            self._c("f=del_email&email_id=%s&sid_token=%s" % (uid, urllib.parse.quote(acc["token"])))
        except Fail:
            pass

    def site(self):
        return "https://www.guerrillamail.com/fr/"


class DropMail(Base):
    name, label = "dropmail", "dropmail.me"
    fallback = ("dropmail.me",)

    def _gql(self, query, token=None):
        p = {"query": query}
        if token:
            p["variables"] = {"id": token}
        d = call("POST", DM, p)
        if d.get("errors"):
            raise Fail(str(d["errors"][0].get("message", "erreur graphql")))
        return d.get("data") or {}

    def create(self, address, password):
        d = self._gql("mutation{introduceSession{id,addresses{address}}}")
        s = d.get("introduceSession") or {}
        a = s.get("addresses") or []
        if not a:
            raise Fail("session vide")
        return s.get("id"), "", (a[0].get("address") or address)

    def ids(self, acc):
        d = self._gql("query ($id: ID!){session(id:$id){mails{id}}}", acc["token"])
        return [m["id"] for m in ((d.get("session") or {}).get("mails") or []) if m.get("id")]

    def fetch(self, acc, uid):
        d = self._gql("query ($id: ID!){session(id:$id){mails{id,fromAddr,headerSubject,text,html}}}",
                      acc["token"])
        for m in ((d.get("session") or {}).get("mails") or []):
            if m.get("id") == uid:
                return {"sender": m.get("fromAddr") or "?", "addr": m.get("fromAddr") or "",
                        "subject": m.get("headerSubject") or "(sans objet)",
                        "text": m.get("text") or "", "html": m.get("html") or "",
                        "atts": [], "date": time.strftime("%d/%m/%Y %H:%M")}
        raise Fail("absent")


class Local(Base):
    name, label = "local", "locale (hors internet)"
    fallback = ("localhost",)

    def create(self, address, password):
        return "", "", address

    def ids(self, acc):
        return []


PROVIDERS = {
    "mail.tm": Rest("mail.tm", "mail.tm", TM, ("euploading.com",)),
    "mail.gw": Rest("mail.gw", "mail.gw", GW, ("mail.gw",)),
    "tempmail.plus": TempPlus(),
    "guerrilla": Guerrilla(),
    "dropmail": DropMail(),
    "local": Local(),
}
ORDER = ["mail.tm"]

LOCK = threading.Lock()
CONN = sqlite3.connect(DB, check_same_thread=False)
CONN.row_factory = sqlite3.Row
CONN.executescript("""
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT, salt TEXT,
  mode TEXT NOT NULL DEFAULT 'account', theme TEXT NOT NULL DEFAULT 'light',
  avatar BLOB, avatar_type TEXT, created REAL NOT NULL, github_id TEXT,
  last_error TEXT, is_admin INTEGER NOT NULL DEFAULT 0,
  is_premium INTEGER NOT NULL DEFAULT 0, display_name TEXT, bio TEXT);
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
  active_account_id INTEGER, created REAL NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT,
  password TEXT, token TEXT, uid TEXT, provider TEXT, created REAL, user_id INTEGER,
  last_error TEXT);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER,
  uid TEXT, sender TEXT, addr TEXT, subject TEXT, body TEXT, html TEXT, atts TEXT, date TEXT,
  seen INTEGER DEFAULT 0, UNIQUE(account_id, uid));
CREATE TABLE IF NOT EXISTS sent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, from_addr TEXT NOT NULL, reply_to TEXT NOT NULL,
  to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
  sender_user_id INTEGER NOT NULL, recipient_user_id INTEGER NOT NULL,
  body TEXT NOT NULL, created REAL NOT NULL, audio BLOB, audio_type TEXT,
  media BLOB, media_type TEXT, reply_to_id INTEGER);
CREATE TABLE IF NOT EXISTS chat_reactions (message_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL, emoji TEXT NOT NULL, created REAL NOT NULL,
  PRIMARY KEY(message_id,user_id,emoji));
CREATE TABLE IF NOT EXISTS chat_groups (id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, owner_user_id INTEGER NOT NULL, created REAL NOT NULL,
  vip_only INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS group_members (group_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  joined REAL NOT NULL, PRIMARY KEY(group_id,user_id));
CREATE TABLE IF NOT EXISTS group_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, sender_name TEXT NOT NULL,
  body TEXT NOT NULL, image BLOB, image_type TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS voice_calls (id TEXT PRIMARY KEY, caller_user_id INTEGER NOT NULL,
  recipient_user_id INTEGER NOT NULL, status TEXT NOT NULL, created REAL NOT NULL,
  updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS call_signals (id INTEGER PRIMARY KEY AUTOINCREMENT,
  call_id TEXT NOT NULL, from_user_id INTEGER NOT NULL, to_user_id INTEGER NOT NULL,
  kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
""")
account_columns = {row["name"] for row in CONN.execute("PRAGMA table_info(accounts)")}
for column, declaration in (("user_id", "INTEGER"), ("last_error", "TEXT")):
    if column not in account_columns:
        CONN.execute("ALTER TABLE accounts ADD COLUMN %s %s" % (column, declaration))
user_columns = {row["name"] for row in CONN.execute("PRAGMA table_info(users)")}
for column, declaration in (("github_id", "TEXT"), ("last_error", "TEXT"),
                            ("is_admin", "INTEGER NOT NULL DEFAULT 0"),
                            ("is_premium", "INTEGER NOT NULL DEFAULT 0"),
                            ("display_name", "TEXT"), ("bio", "TEXT"),
                            ("status_text", "TEXT"),
                            ("accent", "TEXT NOT NULL DEFAULT 'violet'")):
    if column not in user_columns:
        CONN.execute("ALTER TABLE users ADD COLUMN %s %s" % (column, declaration))
chat_columns = {row["name"] for row in CONN.execute("PRAGMA table_info(chat_messages)")}
for column, declaration in (("audio", "BLOB"), ("audio_type", "TEXT"),
                            ("media", "BLOB"), ("media_type", "TEXT"),
                            ("reply_to_id", "INTEGER")):
    if column not in chat_columns:
        CONN.execute("ALTER TABLE chat_messages ADD COLUMN %s %s" % (column, declaration))
group_columns = {row["name"] for row in CONN.execute("PRAGMA table_info(chat_groups)")}
if "vip_only" not in group_columns:
    CONN.execute("ALTER TABLE chat_groups ADD COLUMN vip_only INTEGER NOT NULL DEFAULT 0")
CONN.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_github_id "
             "ON users(github_id) WHERE github_id IS NOT NULL")
CONN.execute("CREATE INDEX IF NOT EXISTS accounts_by_user ON accounts(user_id,id)")
CONN.execute("CREATE INDEX IF NOT EXISTS chat_thread_messages "
             "ON chat_messages(sender_user_id,recipient_user_id,id)")
CONN.execute("CREATE INDEX IF NOT EXISTS chat_recipient_messages "
             "ON chat_messages(recipient_user_id,sender_user_id,id)")
CONN.execute("CREATE INDEX IF NOT EXISTS sent_user_created "
             "ON sent_messages(user_id,created)")
CONN.execute("CREATE INDEX IF NOT EXISTS group_messages_by_group "
             "ON group_messages(group_id,id)")
CONN.execute("CREATE INDEX IF NOT EXISTS group_members_by_user "
             "ON group_members(user_id,group_id)")
CONN.execute("CREATE INDEX IF NOT EXISTS call_signals_recipient_cursor "
             "ON call_signals(to_user_id,id)")
CONN.execute("CREATE INDEX IF NOT EXISTS chat_reactions_by_message "
             "ON chat_reactions(message_id)")
message_columns = {row["name"] for row in CONN.execute("PRAGMA table_info(messages)")}
for column in ("addr", "body", "html", "date"):
    if column not in message_columns:
        CONN.execute("ALTER TABLE messages ADD COLUMN %s TEXT" % column)
        message_columns.add(column)
for current, previous in (("addr", "sender_addr"), ("body", "body_text"),
                          ("html", "body_html"), ("date", "created")):
    if previous in message_columns:
        CONN.execute('UPDATE messages SET "%s" = "%s" '
                     'WHERE "%s" IS NULL OR "%s" = \'\''
                     % (current, previous, current, current))
legacy_accounts = CONN.execute(
    "SELECT id FROM accounts WHERE user_id IS NULL ORDER BY id").fetchall()
if legacy_accounts:
    legacy_user = CONN.execute(
        "SELECT id FROM users WHERE username='invite-existant'").fetchone()
    if legacy_user:
        legacy_user_id = legacy_user["id"]
    else:
        cur = CONN.execute("INSERT INTO users (username,mode,created) VALUES (?,?,?)",
                           ("invite-existant", "guest", time.time()))
        legacy_user_id = cur.lastrowid
    CONN.execute("UPDATE accounts SET user_id=? WHERE user_id IS NULL", (legacy_user_id,))
CONN.commit()

DOMCACHE = {"t": 0, "d": {}}
POLL_RETRY = {}


def slug(user):
    u = "".join(c for c in (user or "").lower() if c.isalnum() or c in "._-")[:26]
    return u or "".join(random.choice(string.ascii_lowercase) for _ in range(9)) + str(random.randint(10, 99))


def password_digest(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310000)
    return salt.hex(), digest.hex()


def verify_password(password, salt, expected):
    if not salt or not expected:
        return False
    _, digest = password_digest(password, bytes.fromhex(salt))
    return hmac.compare_digest(digest, expected)


def ensure_admin_user():
    username = os.environ.get("TEMPMAIL_ADMIN_USERNAME", "").strip()
    password = os.environ.get("TEMPMAIL_ADMIN_PASSWORD", "")
    if not username and not password:
        return
    if not username or not password:
        raise RuntimeError(
            "TEMPMAIL_ADMIN_USERNAME et TEMPMAIL_ADMIN_PASSWORD doivent être définis ensemble.")
    if len(username) > 64 or any(ord(char) < 32 for char in username):
        raise RuntimeError("TEMPMAIL_ADMIN_USERNAME est invalide.")
    if len(password) < 8 or len(password) > 128:
        raise RuntimeError("TEMPMAIL_ADMIN_PASSWORD doit contenir de 8 à 128 caractères.")
    salt, digest = password_digest(password)
    with LOCK:
        row = CONN.execute(
            "SELECT id FROM users WHERE username=? COLLATE NOCASE", (username,)
        ).fetchone()
        if row:
            CONN.execute(
                "UPDATE users SET password_hash=?,salt=?,mode='account',is_admin=1 "
                "WHERE id=?", (digest, salt, row["id"]))
        else:
            CONN.execute(
                "INSERT INTO users (username,password_hash,salt,mode,theme,created,is_admin) "
                "VALUES (?,?,?,'account','light',?,1)",
                (username, digest, salt, time.time()))
        CONN.commit()


ensure_admin_user()


def user_by_id(user_id):
    with LOCK:
        row = CONN.execute(
            "SELECT id,username,mode,theme,avatar_type,last_error,is_admin,is_premium,"
            "display_name,bio,status_text,accent "
            "FROM users WHERE id=?",
            (user_id,)
        ).fetchone()
    return dict(row) if row else None


def admin_users():
    with LOCK:
        rows = CONN.execute(
            "SELECT u.id,u.username,u.mode,u.is_admin,u.is_premium,"
            "(SELECT COUNT(*) FROM accounts a WHERE a.user_id=u.id) AS mailbox_count "
            "FROM users u ORDER BY u.created DESC,u.id DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def mailboxes_for_user(user_id):
    with LOCK:
        rows = CONN.execute(
            "SELECT * FROM accounts WHERE user_id=? ORDER BY id", (user_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def active_mailbox(session):
    boxes = mailboxes_for_user(session["user_id"])
    if not boxes:
        return None, boxes
    active = next((box for box in boxes if box["id"] == session["active_account_id"]), boxes[0])
    if active["id"] != session["active_account_id"]:
        with LOCK:
            CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                         (active["id"], session["token_hash"]))
            CONN.commit()
        session["active_account_id"] = active["id"]
    return active, boxes


def _new_mailbox(username):
    provider = PROVIDERS["mail.tm"]
    domains = all_domains().get(provider.name) or list(provider.fallback)
    if not domains:
        raise Fail("Aucun domaine temporaire n'est disponible pour le moment.")
    address = "%s-%s@%s" % (slug(username)[:20], secrets.token_hex(3), domains[0])
    token, uid, actual_address = provider.create(address, secrets.token_urlsafe(24))
    if not token or not uid or not actual_address:
        raise Fail("Le service n'a pas fourni les informations nécessaires pour créer la boîte.")
    return {"address": actual_address, "token": token, "uid": uid, "provider": provider.name}


def _store_mailboxes(user_id, username, boxes):
    created = []
    try:
        with LOCK:
            for box in boxes:
                cur = CONN.execute(
                    "INSERT INTO accounts (address,password,token,uid,provider,created,user_id,last_error)"
                    " VALUES (?,?,?,?,?,?,?,NULL)",
                    (box["address"], "", box["token"], box["uid"], box["provider"],
                     time.time(), user_id))
                box_id = cur.lastrowid
                now = time.strftime("%Y-%m-%d %H:%M:%S")
                CONN.execute(
                    "INSERT INTO messages (account_id,uid,sender,addr,subject,body,html,atts,date,seen)"
                    " VALUES (?,?,?,?,?,?,?,?,?,1)",
                    (box_id, "welcome-" + secrets.token_hex(8), "Équipe TempMail",
                     "equipe@tempmail.local", "Bienvenue chez TempMail !",
                     "Merci d'avoir rejoint TempMail, %s. Cette adresse est prête à recevoir "
                     "vos messages. Votre boîte est prête pour la réception. "
                     "L'envoi est disponible si le serveur SMTP est configuré." % username,
                     "", "[]", now))
                box["id"] = box_id
                created.append(box)
            CONN.commit()
    except Exception:
        with LOCK:
            CONN.rollback()
        raise
    return created


def set_user_error(user_id, error):
    with LOCK:
        CONN.execute("UPDATE users SET last_error=? WHERE id=?", (error, user_id))
        CONN.commit()
    return user_by_id(user_id)


def create_identity(username, password=None, guest=False):
    username = (username or "").strip()
    if guest:
        username = "invite-" + secrets.token_hex(4)
        salt, digest, mode = None, None, "guest"
    else:
        if not re.fullmatch(r"[A-Za-z0-9._-]{3,30}", username):
            raise Fail("Choisis un identifiant de 3 à 30 caractères (lettres, chiffres, . _ -).")
        if not password or len(password) < 8:
            raise Fail("Le mot de passe doit contenir au moins 8 caractères.")
        if len(password) > 128:
            raise Fail("Le mot de passe est trop long.")
        salt, digest = password_digest(password)
        mode = "account"

    with LOCK:
        if CONN.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE",
                        (username,)).fetchone():
            raise Fail("Cet identifiant est déjà utilisé.")

    try:
        with LOCK:
            cur = CONN.execute(
                "INSERT INTO users (username,password_hash,salt,mode,theme,created)"
                " VALUES (?,?,?,?,?,?)",
                (username, digest, salt, mode, "light", time.time()))
            user_id = cur.lastrowid
            CONN.commit()
        return user_by_id(user_id)
    except sqlite3.IntegrityError as exc:
        raise Fail("Cet identifiant est déjà utilisé.") from exc


def provision_mailboxes(user, target=2):
    limit = PREMIUM_MAILBOX_LIMIT if user.get("is_premium") else FREE_MAILBOX_LIMIT
    if target > limit:
        raise Fail("La limite de %d adresse(s) pour votre compte est atteinte." % limit)
    boxes = mailboxes_for_user(user["id"])
    while len(boxes) < target:
        box = _new_mailbox(user["username"])
        try:
            boxes.extend(_store_mailboxes(user["id"], user["username"], [box]))
        except Exception:
            PROVIDERS[box["provider"]].drop(box)
            raise
    set_user_error(user["id"], None)
    return boxes


EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


def valid_email_address(value):
    return (isinstance(value, str) and len(value) <= 254
            and EMAIL_RE.fullmatch(value) is not None)


def smtp_config():
    host = os.environ.get("TEMPMAIL_SMTP_HOST", "").strip()
    username = os.environ.get("TEMPMAIL_SMTP_USERNAME", "")
    password = os.environ.get("TEMPMAIL_SMTP_PASSWORD", "")
    sender = os.environ.get("TEMPMAIL_SMTP_FROM", "").strip()
    if not any((host, username, password, sender)):
        return None
    if not all((host, username, password, sender)):
        raise Fail("Configuration SMTP incomplète : HOST, USERNAME, PASSWORD et FROM sont requis.")
    try:
        port = int(os.environ.get("TEMPMAIL_SMTP_PORT", "587"))
    except ValueError as error:
        raise Fail("TEMPMAIL_SMTP_PORT doit être un numéro de port.") from error
    if not 1 <= port <= 65535:
        raise Fail("TEMPMAIL_SMTP_PORT doit être compris entre 1 et 65535.")
    security = os.environ.get(
        "TEMPMAIL_SMTP_SECURITY", "ssl" if port == 465 else "starttls"
    ).strip().lower()
    if security not in ("ssl", "starttls"):
        raise Fail("TEMPMAIL_SMTP_SECURITY doit valoir ssl ou starttls.")
    from_address = email.utils.parseaddr(sender)[1]
    if "\r" in sender or "\n" in sender or not valid_email_address(from_address):
        raise Fail("TEMPMAIL_SMTP_FROM doit être une adresse vérifiée valide.")
    if "\r" in host or "\n" in host:
        raise Fail("TEMPMAIL_SMTP_HOST est invalide.")
    return {
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "sender": sender,
        "from_address": from_address,
        "security": security,
    }


def validate_outgoing_email(to_addr, reply_to, subject, body):
    if not valid_email_address(to_addr):
        raise Fail("Adresse destinataire invalide.")
    if not valid_email_address(reply_to):
        raise Fail("Adresse de réponse invalide.")
    if not subject or len(subject) > 200 or "\r" in subject or "\n" in subject:
        raise Fail("L'objet doit contenir au maximum 200 caractères, sans retour à la ligne.")
    if not body.strip() or len(body) > 20000:
        raise Fail("Le message doit contenir du texte et ne pas dépasser 20 000 caractères.")


def deliver_internal_email(sender, reply_to, to_addr, subject, body):
    with LOCK:
        recipients = CONN.execute(
            "SELECT a.id FROM accounts a JOIN users u ON u.id=a.user_id "
            "WHERE lower(a.address)=lower(?) ORDER BY a.id",
            (to_addr,)
        ).fetchall()
        if not recipients:
            return False
        created = time.time()
        date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
        uid = "internal-" + secrets.token_hex(16)
        for recipient in recipients:
            CONN.execute(
                "INSERT INTO messages (account_id,uid,sender,addr,subject,body,html,atts,date,seen) "
                "VALUES (?,?,?,?,?,?,?,'[]',?,0)",
                (recipient["id"], uid, sender, reply_to, subject, body, "", date))
        CONN.commit()
    return True


def send_external_email(to_addr, reply_to, subject, body):
    config = smtp_config()
    if not config:
        raise Fail("L'envoi externe n'est pas configuré via SMTP.")
    validate_outgoing_email(to_addr, reply_to, subject, body)

    message = email.message.EmailMessage()
    message["From"] = config["sender"]
    message["To"] = to_addr
    message["Reply-To"] = reply_to
    message["Subject"] = subject
    message["Date"] = email.utils.formatdate(localtime=True)
    message.set_content(body)
    try:
        if config["security"] == "ssl":
            client = smtplib.SMTP_SSL(
                config["host"], config["port"], timeout=25,
                context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(config["host"], config["port"], timeout=25)
        with client:
            client.ehlo()
            if config["security"] == "starttls":
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
            client.login(config["username"], config["password"])
            refused = client.send_message(
                message, from_addr=config["from_address"], to_addrs=[to_addr])
        if refused:
            raise Fail("Le serveur SMTP a refusé le destinataire.")
    except smtplib.SMTPException as error:
        raise Fail("Échec SMTP : %s" % error) from error
    except OSError as error:
        raise Fail("Serveur SMTP injoignable : %s" % error) from error


def chat_peer_by_email(user_id, address):
    if not valid_email_address(address):
        return None
    with LOCK:
        row = CONN.execute(
            "SELECT DISTINCT u.id,u.username,COALESCE(u.display_name,u.username) AS display_name,"
            "a.address FROM accounts a "
            "JOIN users u ON u.id=a.user_id "
            "WHERE lower(a.address)=lower(?) AND u.id<>? LIMIT 1",
            (address, user_id)
        ).fetchone()
    return dict(row) if row else None


def chat_messages_for(user_id, peer_id, after=0):
    with LOCK:
        fields = (
            "SELECT m.id,m.sender_user_id,m.body,m.created,m.audio_type,"
            "m.audio IS NOT NULL AS has_audio,m.media_type,"
            "m.media IS NOT NULL AS has_media,m.reply_to_id,"
            "u.username,COALESCE(u.display_name,u.username) AS sender_name,"
            "u.is_premium,u.is_admin,r.id AS reply_id,r.sender_user_id AS reply_sender_id,"
            "COALESCE(ru.display_name,ru.username) AS reply_sender,"
            "r.body AS reply_body,r.audio IS NOT NULL AS reply_has_audio,"
            "r.media IS NOT NULL AS reply_has_media "
            "FROM chat_messages m JOIN users u ON u.id=m.sender_user_id "
            "LEFT JOIN chat_messages r ON r.id=m.reply_to_id "
            "LEFT JOIN users ru ON ru.id=r.sender_user_id ")
        if after:
            rows = CONN.execute(
                fields + "WHERE m.id>? AND ((m.sender_user_id=? AND m.recipient_user_id=?) "
                "OR (m.sender_user_id=? AND m.recipient_user_id=?)) "
                "ORDER BY m.id ASC LIMIT 100",
                (after, user_id, peer_id, peer_id, user_id)
            ).fetchall()
        else:
            rows = CONN.execute(
                fields + "WHERE (m.sender_user_id=? AND m.recipient_user_id=?) "
                "OR (m.sender_user_id=? AND m.recipient_user_id=?) "
                "ORDER BY m.id DESC LIMIT 100",
                (user_id, peer_id, peer_id, user_id)
            ).fetchall()
        items = [dict(row) for row in rows]
        reaction_rows = []
        if items:
            ids = [item["id"] for item in items]
            placeholders = ",".join("?" for _ in ids)
            reaction_rows = CONN.execute(
                "SELECT message_id,emoji,COUNT(*) AS count,"
                "SUM(CASE WHEN user_id=? THEN 1 ELSE 0 END) AS mine "
                "FROM chat_reactions WHERE message_id IN (%s) GROUP BY message_id,emoji"
                % placeholders,
                (user_id, *ids)
            ).fetchall()
    if not after:
        items.reverse()
    reactions = {}
    for row in reaction_rows:
        reactions.setdefault(row["message_id"], []).append({
            "emoji": row["emoji"], "count": row["count"], "mine": bool(row["mine"]),
        })
    return [{
        "id": item["id"],
        "mine": item["sender_user_id"] == user_id,
        "sender": item["sender_name"],
        "badges": (["VIP"] if item["is_premium"] else [])
                  + (["ADMIN"] if item["is_admin"] else []),
        "body": item["body"],
        "audio_url": "/api/chat/audio?id=%d" % item["id"] if item["has_audio"] else "",
        "audio_type": item["audio_type"] or "",
        "media_url": "/api/chat/media?id=%d" % item["id"] if item["has_media"] else "",
        "media_type": item["media_type"] or "",
        "reply_to": ({
            "id": item["reply_id"],
            "sender": item["reply_sender"],
            "body": (item["reply_body"] or "")[:240],
            "has_audio": bool(item["reply_has_audio"]),
            "has_media": bool(item["reply_has_media"]),
        } if item["reply_id"] else None),
        "reactions": reactions.get(item["id"], []),
        "time": time.strftime("%H:%M", time.localtime(item["created"])),
    } for item in items]


def recent_chat_peers(user_id):
    with LOCK:
        rows = CONN.execute(
            "SELECT u.id,u.username,COALESCE(u.display_name,u.username) AS display_name,"
            "u.status_text,u.accent,u.is_premium,u.is_admin,"
            "MIN(a.address) AS address,MAX(m.id) AS latest_id "
            "FROM chat_messages m "
            "JOIN users u ON u.id=CASE WHEN m.sender_user_id=? "
            "THEN m.recipient_user_id ELSE m.sender_user_id END "
            "JOIN accounts a ON a.user_id=u.id "
            "WHERE m.sender_user_id=? OR m.recipient_user_id=? "
            "GROUP BY u.id ORDER BY latest_id DESC LIMIT 50",
            (user_id, user_id, user_id)
        ).fetchall()
    return [dict(row) for row in rows]


def valid_voice_note(audio_type, raw):
    if not isinstance(audio_type, str) or len(audio_type) > 80:
        return False
    mime = (audio_type or "").split(";", 1)[0].strip().lower()
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_VOICE_NOTE_BYTES:
        return False
    if mime == "audio/webm":
        return raw.startswith(b"\x1a\x45\xdf\xa3")
    if mime == "audio/ogg":
        return raw.startswith(b"OggS")
    if mime == "audio/mp4":
        return len(raw) >= 12 and raw[4:8] == b"ftyp"
    if mime == "audio/wav":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    if mime == "audio/mpeg":
        return raw.startswith(b"ID3") or (
            len(raw) > 1 and raw[0] == 0xff and raw[1] & 0xe0 == 0xe0)
    return False


def valid_gif_data(raw):
    if (not isinstance(raw, bytes) or len(raw) < 15
            or len(raw) > MAX_CHAT_GIF_BYTES
            or raw[:6] not in (b"GIF87a", b"GIF89a")
            or raw[-1:] != b";"):
        return False
    width = int.from_bytes(raw[6:8], "little")
    height = int.from_bytes(raw[8:10], "little")
    return 0 < width <= 4096 and 0 < height <= 4096


def create_chat_message(sender_id, recipient_id, body, audio=None, audio_type="",
                        media=None, media_type="", reply_to_id=None):
    if not isinstance(body, str):
        raise Fail("Le texte du message est invalide.")
    body = body.strip()
    if len(body) > 2000 or (not body and audio is None and media is None):
        raise Fail("Le message doit contenir du texte, un vocal ou un GIF, avec 2 000 caractères maximum.")
    if audio is not None and media is not None:
        raise Fail("Un message peut contenir un vocal ou un GIF, pas les deux.")
    if audio is not None and not valid_voice_note(audio_type, audio):
        raise Fail("Le fichier vocal est invalide ou trop volumineux.")
    if media is not None and not valid_gif_data(media):
        raise Fail("Le GIF est invalide ou dépasse 4 Mo.")
    if audio is not None:
        audio_type = audio_type.split(";", 1)[0].strip().lower()
    if media is not None:
        media_type = "image/gif"
    if reply_to_id is not None and (
            not isinstance(reply_to_id, int) or isinstance(reply_to_id, bool)
            or reply_to_id <= 0):
        raise Fail("Le message auquel tu réponds est invalide.")
    if sender_id == recipient_id:
        raise Fail("Tu ne peux pas t'envoyer un message à toi-même.")
    now = time.time()
    with LOCK:
        if not CONN.execute("SELECT 1 FROM users WHERE id=?", (recipient_id,)).fetchone():
            raise Fail("Ce compte n'est plus disponible.")
        if reply_to_id is not None and not CONN.execute(
                "SELECT 1 FROM chat_messages WHERE id=? AND "
                "((sender_user_id=? AND recipient_user_id=?) OR "
                "(sender_user_id=? AND recipient_user_id=?))",
                (reply_to_id, sender_id, recipient_id, recipient_id, sender_id)
        ).fetchone():
            raise Fail("Le message auquel tu réponds est introuvable.", 404)
        sent = CONN.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE sender_user_id=? AND created>?",
            (sender_id, now - 60)
        ).fetchone()[0]
        if sent >= 30:
            raise Fail("Limite de 30 messages par minute atteinte.", 429)
        if audio is not None:
            voice_count = CONN.execute(
                "SELECT COUNT(*) FROM chat_messages "
                "WHERE sender_user_id=? AND audio IS NOT NULL AND created>?",
                (sender_id, now - 3600)
            ).fetchone()[0]
            if voice_count >= MAX_VOICE_NOTES_PER_HOUR:
                raise Fail("Limite de 20 vocaux par heure atteinte.", 429)
        if media is not None:
            gif_count = CONN.execute(
                "SELECT COUNT(*) FROM chat_messages "
                "WHERE sender_user_id=? AND media IS NOT NULL AND created>?",
                (sender_id, now - 3600)
            ).fetchone()[0]
            if gif_count >= MAX_CHAT_GIFS_PER_HOUR:
                raise Fail("Limite de 20 GIF par heure atteinte.", 429)
        cur = CONN.execute(
            "INSERT INTO chat_messages "
            "(sender_user_id,recipient_user_id,body,created,audio,audio_type,"
            "media,media_type,reply_to_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (sender_id, recipient_id, body, now, audio, audio_type or None,
             media, media_type or None, reply_to_id))
        CONN.commit()
        return cur.lastrowid


def toggle_chat_reaction(user_id, message_id, emoji):
    if emoji not in CHAT_REACTIONS:
        raise Fail("Réaction non autorisée.")
    with LOCK:
        message = CONN.execute(
            "SELECT 1 FROM chat_messages WHERE id=? AND "
            "(sender_user_id=? OR recipient_user_id=?)",
            (message_id, user_id, user_id)
        ).fetchone()
        if not message:
            raise Fail("Message introuvable.", 404)
        existing = CONN.execute(
            "SELECT 1 FROM chat_reactions WHERE message_id=? AND user_id=? AND emoji=?",
            (message_id, user_id, emoji)
        ).fetchone()
        if existing:
            CONN.execute(
                "DELETE FROM chat_reactions WHERE message_id=? AND user_id=? AND emoji=?",
                (message_id, user_id, emoji))
        else:
            CONN.execute(
                "INSERT INTO chat_reactions(message_id,user_id,emoji,created) "
                "VALUES(?,?,?,?)", (message_id, user_id, emoji, time.time()))
        CONN.commit()
        return not existing


def expire_voice_calls():
    now = time.time()
    with LOCK:
        CONN.execute(
            "UPDATE voice_calls SET status='missed',updated=? "
            "WHERE status='ringing' AND updated<?", (now, now - 90))
        CONN.execute(
            "UPDATE voice_calls SET status='ended',updated=? "
            "WHERE status='accepted' AND updated<?", (now, now - 4 * 3600))
        CONN.execute("DELETE FROM call_signals WHERE created<?", (now - 600,))
        CONN.execute(
            "DELETE FROM voice_calls WHERE status IN ('ended','rejected','missed') AND created<?",
            (now - 86400,))
        CONN.commit()


def create_voice_call(caller_id, address):
    if not isinstance(address, str) or not address.strip():
        raise Fail("Saisis une adresse TempMail valide.")
    peer = chat_peer_by_email(caller_id, (address or "").strip())
    if not peer:
        raise Fail("Aucun compte TempMail ne possède cette adresse.")
    now = time.time()
    expire_voice_calls()
    with LOCK:
        recent = CONN.execute(
            "SELECT COUNT(*) FROM voice_calls WHERE caller_user_id=? AND created>?",
            (caller_id, now - 60)
        ).fetchone()[0]
        if recent >= 5:
            raise Fail("Trop d’appels lancés. Réessaie dans une minute.", 429)
        active = CONN.execute(
            "SELECT 1 FROM voice_calls WHERE status IN ('ringing','accepted') "
            "AND updated>? AND (caller_user_id IN (?,?) OR recipient_user_id IN (?,?)) LIMIT 1",
            (now - 4 * 3600, caller_id, peer["id"], caller_id, peer["id"])
        ).fetchone()
        if active:
            raise Fail("Une des deux personnes est déjà en appel.", 409)
        call_id = secrets.token_urlsafe(18)
        CONN.execute(
            "INSERT INTO voice_calls (id,caller_user_id,recipient_user_id,status,created,updated) "
            "VALUES (?,?,?,'ringing',?,?)",
            (call_id, caller_id, peer["id"], now, now))
        CONN.commit()
    return call_id, peer


def send_voice_signal(user_id, call_id, kind, payload):
    if kind not in ("offer", "answer", "ice", "accept", "reject", "hangup"):
        raise Fail("Type de signal d’appel invalide.")
    if not isinstance(payload, dict):
        raise Fail("Le signal d’appel doit être un objet JSON.")
    if kind in ("offer", "answer"):
        if payload.get("type") != kind or not isinstance(payload.get("sdp"), str):
            raise Fail("Description d’appel invalide.")
        if len(payload["sdp"]) > 65536:
            raise Fail("Description d’appel trop volumineuse.", 413)
    if kind == "ice":
        candidate = payload.get("candidate")
        if candidate is not None:
            if isinstance(candidate, dict):
                candidate_text = candidate.get("candidate", "")
                if (not isinstance(candidate_text, str) or len(candidate_text) > 4096
                        or (candidate.get("sdpMid") is not None
                            and (not isinstance(candidate.get("sdpMid"), str)
                                 or len(candidate["sdpMid"]) > 256))
                        or (candidate.get("sdpMLineIndex") is not None
                            and not isinstance(candidate.get("sdpMLineIndex"), int))
                        or (candidate.get("usernameFragment") is not None
                            and (not isinstance(candidate.get("usernameFragment"), str)
                                 or len(candidate["usernameFragment"]) > 256))):
                    raise Fail("Candidat réseau invalide.")
            elif not isinstance(candidate, str) or len(candidate) > 4096:
                raise Fail("Candidat réseau invalide.")
    now = time.time()
    with LOCK:
        call = CONN.execute(
            "SELECT caller_user_id,recipient_user_id,status,updated FROM voice_calls WHERE id=?",
            (call_id,)
        ).fetchone()
        if not call or user_id not in (call["caller_user_id"], call["recipient_user_id"]):
            raise Fail("Appel introuvable.", 404)
        if now - call["updated"] > 4 * 3600 or call["status"] not in ("ringing", "accepted"):
            raise Fail("Cet appel n’est plus actif.", 410)
        recent_signals = CONN.execute(
            "SELECT COUNT(*) FROM call_signals WHERE call_id=? AND from_user_id=? AND created>?",
            (call_id, user_id, now - 60)
        ).fetchone()[0]
        if recent_signals >= 120:
            raise Fail("Trop de signaux d’appel. Réessaie dans une minute.", 429)
        caller = user_id == call["caller_user_id"]
        allowed = (
            (kind == "offer" and caller and call["status"] == "ringing")
            or (kind in ("accept", "reject") and not caller and call["status"] == "ringing")
            or (kind == "answer" and not caller and call["status"] == "accepted")
            or (kind == "ice" and call["status"] in ("ringing", "accepted"))
            or kind == "hangup"
        )
        if not allowed:
            raise Fail("Ce signal n’est pas autorisé pour cet appel.", 409)
        recipient_id = (call["recipient_user_id"] if caller
                        else call["caller_user_id"])
        if kind == "accept":
            CONN.execute("UPDATE voice_calls SET status='accepted',updated=? WHERE id=?",
                         (now, call_id))
        elif kind in ("reject", "hangup"):
            CONN.execute("UPDATE voice_calls SET status=?,updated=? WHERE id=?",
                         ("rejected" if kind == "reject" else "ended", now, call_id))
        else:
            CONN.execute("UPDATE voice_calls SET updated=? WHERE id=?", (now, call_id))
        CONN.execute(
            "INSERT INTO call_signals (call_id,from_user_id,to_user_id,kind,payload,created) "
            "VALUES (?,?,?,?,?,?)",
            (call_id, user_id, recipient_id, kind,
             json.dumps(payload, separators=(",", ":")), now))
        CONN.commit()


def voice_call_events(user_id, after):
    expire_voice_calls()
    with LOCK:
        rows = CONN.execute(
            "SELECT s.id,s.call_id,s.kind,s.payload,s.created,u.username,"
            "(SELECT MIN(a.address) FROM accounts a WHERE a.user_id=u.id) AS address "
            "FROM call_signals s JOIN users u ON u.id=s.from_user_id "
            "WHERE s.to_user_id=? AND s.id>? ORDER BY s.id ASC LIMIT 100",
            (user_id, after)
        ).fetchall()
        incoming = CONN.execute(
            "SELECT c.id,c.created,u.username,"
            "COALESCE(u.display_name,u.username) AS display_name,"
            "(SELECT MIN(a.address) FROM accounts a WHERE a.user_id=u.id) AS address "
            "FROM voice_calls c JOIN users u ON u.id=c.caller_user_id "
            "WHERE c.recipient_user_id=? AND c.status='ringing' AND c.updated>? "
            "ORDER BY c.created DESC LIMIT 10",
            (user_id, time.time() - 90)
        ).fetchall()
    signals = []
    for row in rows:
        signal = dict(row)
        signal["payload"] = json.loads(signal["payload"])
        signals.append(signal)
    return signals, [dict(row) for row in incoming]


def create_session(user_id, active_account_id, mode):
    token = secrets.token_urlsafe(32)
    lifetime = 7 * 24 * 3600 if mode == "guest" else 30 * 24 * 3600
    created = time.time()
    with LOCK:
        CONN.execute("DELETE FROM sessions WHERE expires<?", (created,))
        CONN.execute("INSERT INTO sessions (token_hash,user_id,active_account_id,created,expires)"
                     " VALUES (?,?,?,?,?)",
                     (hashlib.sha256(token.encode()).hexdigest(), user_id,
                      active_account_id, created, created + lifetime))
        CONN.commit()
    return token, lifetime


def login_user(username, password):
    with LOCK:
        row = CONN.execute(
            "SELECT id,username,password_hash,salt,mode FROM users "
            "WHERE username=? COLLATE NOCASE", ((username or "").strip(),)
        ).fetchone()
    if not row or row["mode"] != "account":
        return None
    if not verify_password(password or "", row["salt"], row["password_hash"]):
        return None
    return user_by_id(row["id"])


def session_info(token):
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with LOCK:
        row = CONN.execute(
            "SELECT s.token_hash,s.user_id,s.active_account_id,s.expires,"
            "u.username,u.mode,u.theme,u.avatar_type,u.is_admin,u.is_premium,"
            "u.status_text,u.accent "
            "FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=? AND s.expires>?",
            (token_hash, time.time())
        ).fetchone()
    return dict(row) if row else None


def legacy_user():
    with LOCK:
        row = CONN.execute(
            "SELECT id,username,mode,theme,avatar_type FROM users "
            "WHERE username='invite-existant' AND mode='guest'"
        ).fetchone()
    return dict(row) if row else None


def add_mailbox_for_user(user):
    boxes = mailboxes_for_user(user["id"])
    limit = PREMIUM_MAILBOX_LIMIT if user.get("is_premium") else FREE_MAILBOX_LIMIT
    if len(boxes) >= limit:
        raise Fail("La limite de %d adresse(s) pour votre compte est atteinte." % limit)
    return provision_mailboxes(user, len(boxes) + 1)[-1]


def groups_for_user(user_id):
    with LOCK:
        rows = CONN.execute(
            "SELECT g.id,g.name,g.owner_user_id,g.vip_only,"
            "(SELECT COUNT(*) FROM group_members m WHERE m.group_id=g.id) AS member_count "
            "FROM chat_groups g JOIN group_members mine ON mine.group_id=g.id "
            "JOIN users me ON me.id=mine.user_id "
            "WHERE mine.user_id=? AND (g.vip_only=0 OR me.is_premium=1) "
            "ORDER BY g.created DESC,g.id DESC",
            (user_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def group_for_user(group_id, user_id):
    with LOCK:
        row = CONN.execute(
            "SELECT g.id,g.name,g.owner_user_id,g.vip_only FROM chat_groups g "
            "JOIN group_members m ON m.group_id=g.id JOIN users me ON me.id=m.user_id "
            "WHERE g.id=? AND m.user_id=? AND (g.vip_only=0 OR me.is_premium=1)",
            (group_id, user_id)
        ).fetchone()
    return dict(row) if row else None


def group_members_for(group_id):
    with LOCK:
        rows = CONN.execute(
            "SELECT u.id,u.username,u.display_name FROM group_members m "
            "JOIN users u ON u.id=m.user_id WHERE m.group_id=? "
            "ORDER BY m.joined,u.username",
            (group_id,)
        ).fetchall()
    return [dict(row) for row in rows]


def create_group(owner, name, vip_only=False):
    name = (name or "").strip()
    if not 2 <= len(name) <= 40:
        raise Fail("Le nom du groupe doit contenir de 2 à 40 caractères.")
    if vip_only and not owner.get("is_premium"):
        raise Fail("La création de salons VIP est réservée aux comptes VIP.", 403)
    with LOCK:
        count = CONN.execute(
            "SELECT COUNT(*) FROM group_members WHERE user_id=?", (owner["id"],)
        ).fetchone()[0]
        if count >= 25:
            raise Fail("Limite de 25 groupes atteinte.")
        cur = CONN.execute(
            "INSERT INTO chat_groups(name,owner_user_id,created,vip_only) VALUES(?,?,?,?)",
            (name, owner["id"], time.time(), int(bool(vip_only))))
        group_id = cur.lastrowid
        CONN.execute(
            "INSERT INTO group_members(group_id,user_id,joined) VALUES(?,?,?)",
            (group_id, owner["id"], time.time()))
        CONN.commit()
    return group_id


def add_group_member(group_id, actor_id, username):
    username = (username or "").strip()
    with LOCK:
        group = CONN.execute(
            "SELECT owner_user_id,vip_only FROM chat_groups WHERE id=?", (group_id,)
        ).fetchone()
        if not group or group["owner_user_id"] != actor_id:
            raise Fail("Seul le créateur du groupe peut ajouter des membres.")
        if group["vip_only"]:
            actor = CONN.execute(
                "SELECT is_premium FROM users WHERE id=?", (actor_id,)
            ).fetchone()
            if not actor or not actor["is_premium"]:
                raise Fail("La gestion de ce salon est réservée aux membres VIP.", 403)
        member = CONN.execute(
            "SELECT id FROM users WHERE username=? COLLATE NOCASE AND mode='account'",
            (username,)
        ).fetchone()
        if not member:
            raise Fail("Aucun compte permanent ne correspond à cet identifiant.")
        if group["vip_only"]:
            premium = CONN.execute(
                "SELECT is_premium FROM users WHERE id=?", (member["id"],)
            ).fetchone()
            if not premium or not premium["is_premium"]:
                raise Fail("Ce salon est réservé aux membres VIP.", 403)
        current = CONN.execute(
            "SELECT COUNT(*) FROM group_members WHERE group_id=?", (group_id,)
        ).fetchone()[0]
        if current >= 30:
            raise Fail("Un groupe est limité à 30 membres.")
        try:
            CONN.execute(
                "INSERT INTO group_members(group_id,user_id,joined) VALUES(?,?,?)",
                (group_id, member["id"], time.time()))
            CONN.commit()
        except sqlite3.IntegrityError as exc:
            CONN.rollback()
            raise Fail("Cette personne est déjà dans le groupe.") from exc
    return member["id"]


def group_messages_for(group_id, user_id, after=0):
    with LOCK:
        if after:
            rows = CONN.execute(
                "SELECT g.id,g.user_id,g.sender_name,g.body,"
                "g.image IS NOT NULL AS has_image,g.image_type,g.created,"
                "COALESCE(u.is_premium,0) AS is_premium,"
                "COALESCE(u.is_admin,0) AS is_admin FROM group_messages g "
                "LEFT JOIN users u ON u.id=g.user_id "
                "WHERE g.group_id=? AND g.id>? ORDER BY g.id ASC LIMIT 50",
                (group_id, after)
            ).fetchall()
        else:
            rows = CONN.execute(
                "SELECT g.id,g.user_id,g.sender_name,g.body,"
                "g.image IS NOT NULL AS has_image,g.image_type,g.created,"
                "COALESCE(u.is_premium,0) AS is_premium,"
                "COALESCE(u.is_admin,0) AS is_admin FROM group_messages g "
                "LEFT JOIN users u ON u.id=g.user_id "
                "WHERE g.group_id=? ORDER BY g.id DESC LIMIT 50",
                (group_id,)
            ).fetchall()
    messages = [dict(row) for row in rows]
    if not after:
        messages.reverse()
    return [{
        "id": item["id"],
        "sender": item["sender_name"],
        "badges": (["VIP"] if item["is_premium"] else [])
                  + (["ADMIN"] if item["is_admin"] else []),
        "body": item["body"],
        "image": bool(item["has_image"]),
        "image_type": item["image_type"] or "",
        "image_url": "/api/groups/image?id=%d" % item["id"] if item["has_image"] else "",
        "time": time.strftime("%H:%M", time.localtime(item["created"])),
        "mine": item["user_id"] == user_id,
    } for item in messages]


def inbox_messages_for(account_id, query=""):
    with LOCK:
        rows = CONN.execute(
            "SELECT id,sender,subject,date,seen FROM messages "
            "WHERE account_id=? ORDER BY id DESC LIMIT 200",
            (account_id,)
        ).fetchall()
    items = [dict(row) for row in rows]
    query = (query or "").lower()
    if query:
        items = [message for message in items
                 if query in ((message["sender"] or "") + " "
                              + (message["subject"] or "")).lower()]
    return items


def valid_image_data(mime, raw):
    return (
        (mime == "image/gif" and valid_gif_data(raw)) or
        (mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or
        (mime == "image/jpeg" and raw.startswith(b"\xff\xd8\xff")) or
        (mime == "image/webp" and len(raw) >= 12 and raw[:4] == b"RIFF"
         and raw[8:12] == b"WEBP")
    )


def store_group_message(group_id, user, body, image_type="", image_data=""):
    if not isinstance(body, str) or len(body) > 2000:
        raise Fail("Le message ne peut pas dépasser 2 000 caractères.")
    image = b""
    if image_data:
        try:
            image = base64.b64decode(image_data, validate=True)
        except (binascii.Error, ValueError, TypeError) as error:
            raise Fail("Image invalide.") from error
        image_limit = MAX_CHAT_GIF_BYTES if image_type == "image/gif" else 1048576
        if len(image) > image_limit:
            raise Fail("GIF trop lourd (4 Mo maximum)." if image_type == "image/gif"
                       else "Photo trop lourde (1 Mo maximum).")
        if not valid_image_data(image_type, image):
            raise Fail("Format accepté : JPG, PNG, WebP ou GIF.")
    elif image_type:
        raise Fail("Données de photo manquantes.")
    if not body.strip() and not image:
        raise Fail("Écris un message ou ajoute une image.")
    with LOCK:
        member = CONN.execute(
            "SELECT 1 FROM group_members WHERE group_id=? AND user_id=?",
            (group_id, user["id"])
        ).fetchone()
        if not member:
            raise Fail("Tu ne fais pas partie de ce groupe.")
        created = time.time()
        cur = CONN.execute(
            "INSERT INTO group_messages "
            "(group_id,user_id,sender_name,body,image,image_type,created) "
            "VALUES (?,?,?,?,?,?,?)",
            (group_id, user["id"], user.get("display_name") or user["username"],
             body, image or None, image_type or None, created))
        CONN.commit()
        return cur.lastrowid


def discord_invite_url():
    url = os.environ.get("TEMPMAIL_DISCORD_URL", "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname in ("discord.gg", "discord.com"):
        return url
    return ""


def all_domains():
    """Domaines par service, en cache 5 min."""
    if time.time() - DOMCACHE["t"] < 300 and DOMCACHE["d"]:
        return DOMCACHE["d"]

    def one(name):
        p = PROVIDERS[name]
        try:
            return name, p.domains() or list(p.fallback)
        except Exception:
            return name, list(p.fallback)

    res = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, d in pool.map(one, ORDER):
            res[name] = d
    DOMCACHE["d"] = res
    DOMCACHE["t"] = time.time()
    return res


def poll():
    while True:
        with LOCK:
            accounts = [dict(row) for row in CONN.execute(
                "SELECT * FROM accounts WHERE provider!='local'").fetchall()]
        if not accounts:
            time.sleep(3)
            continue
        for acc in accounts:
            prov = PROVIDERS.get(acc["provider"] or "")
            if not prov:
                continue
            if POLL_RETRY.get(acc["id"], 0) > time.time():
                continue
            try:
                for uid in prov.ids(acc):
                    with LOCK:
                        if CONN.execute("SELECT 1 FROM messages WHERE account_id=? AND uid=?",
                                        (acc["id"], uid)).fetchone():
                            continue
                    d = prov.fetch(acc, uid)
                    with LOCK:
                        CONN.execute("INSERT OR IGNORE INTO messages (account_id,uid,sender,addr,subject,"
                                     "body,html,atts,date) VALUES (?,?,?,?,?,?,?,?,?)",
                                     (acc["id"], uid, d["sender"], d["addr"], d["subject"],
                                      d["text"], d["html"], json.dumps(d["atts"]), d["date"]))
                        CONN.commit()
                with LOCK:
                    CONN.execute("UPDATE accounts SET last_error=NULL WHERE id=?", (acc["id"],))
                    CONN.commit()
                POLL_RETRY.pop(acc["id"], None)
            except Exception as e:
                if isinstance(e, Fail) and e.status == 429:
                    delay = max(30, min(e.retry_after or 60, 3600))
                    POLL_RETRY[acc["id"]] = time.time() + delay
                with LOCK:
                    CONN.execute("UPDATE accounts SET last_error=? WHERE id=?",
                                 (str(e), acc["id"]))
                    CONN.commit()
        time.sleep(4)


CSS = """
:root{--bg:#f7f7fc;--ink:#191a2b;--dim:#68697c;--dim2:#9293a4;--card:#fff;--ln:#e8e8f1;
--ln2:#d9d9e7;--field:#fcfcfe;--soft:#f7f6fb;--header-bg:rgba(255,255,255,.82);
--ac:#5b55e7;--ac2:#9c4dcc;--ok:#0d9488;--bad:#d83d62;--warn:#a86108;
--serif:Georgia,"Iowan Old Style","Times New Roman",serif;
--mono:ui-monospace,"SFMono-Regular",Menlo,Consolas,monospace}
body[data-theme=dark]{--bg:#11121b;--ink:#f2f1ff;--dim:#b7b6c8;--dim2:#9292aa;
--card:#1b1c2b;--ln:#303145;--ln2:#41435a;--field:#171825;--soft:#222337;
--header-bg:rgba(22,23,36,.88);--ac:#a19aff;--ac2:#d092ef;--ok:#53d6bd;--bad:#ff7892;--warn:#f2bb68}
*{box-sizing:border-box}html,body{min-height:100%}
body{min-height:100vh;margin:0;display:flex;flex-direction:column;color:var(--ink);
font:15px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
background-color:var(--bg);background-image:radial-gradient(ellipse at 8% 0%,rgba(91,85,231,.12),transparent 38%),
radial-gradient(ellipse at 94% 22%,rgba(156,77,204,.08),transparent 32%),
linear-gradient(rgba(35,35,60,.025) 1px,transparent 1px),
linear-gradient(90deg,rgba(35,35,60,.025) 1px,transparent 1px);
background-size:auto,auto,36px 36px,36px 36px;background-attachment:fixed;overflow-x:hidden}
body[data-theme=dark]{background-image:radial-gradient(ellipse at 8% 0%,rgba(91,85,231,.16),transparent 38%),
radial-gradient(ellipse at 94% 22%,rgba(156,77,204,.1),transparent 32%),
linear-gradient(rgba(220,220,255,.025) 1px,transparent 1px),
linear-gradient(90deg,rgba(220,220,255,.025) 1px,transparent 1px)}
::selection{background:#ddd9ff}
header{display:flex;align-items:center;gap:12px;padding:15px 26px;background:var(--header-bg);
backdrop-filter:blur(18px);border-bottom:1px solid var(--ln);position:sticky;top:0;z-index:20;
box-shadow:0 6px 26px rgba(34,30,75,.045)}
.wm{display:flex;align-items:center;gap:9px;font-weight:800;letter-spacing:.06em;font-size:13px;color:inherit;text-decoration:none}
.wm .sq{width:29px;height:29px;border-radius:9px;background:linear-gradient(140deg,var(--ac),var(--ac2));
display:grid;place-items:center;box-shadow:0 6px 18px rgba(91,85,231,.3);
transform:perspective(200px) rotateY(-12deg) rotateX(7deg);transition:transform .35s cubic-bezier(.2,.8,.2,1)}
.wm:hover .sq{transform:perspective(200px) rotateY(18deg) rotateX(-8deg) translateY(-2px)}
.wm .sq svg{width:12px;height:12px}
.v{font-size:9px;font-weight:800;letter-spacing:.1em;color:var(--ac);background:#eeecff;padding:2.5px 6px;border-radius:5px}
.sp{flex:1}
button,.btn{font:inherit;font-size:12.5px;font-weight:600;cursor:pointer;padding:9px 14px;border-radius:9px;
border:1px solid var(--ln2);background:var(--card);color:var(--ink);transition:transform .18s ease,box-shadow .18s ease,
border-color .18s ease,background .18s ease;text-decoration:none;display:inline-block;
box-shadow:0 3px 9px rgba(31,32,55,.07);transform:translateZ(0);transform-style:preserve-3d}
button:hover,.btn:hover{transform:translateY(-3px) rotateX(2deg);border-color:#b9b6d2;background:var(--card);
box-shadow:0 12px 25px rgba(45,42,90,.14)}
button:active,.btn:active{transform:translateY(0) scale(.97)}
@keyframes button-pop{0%{box-shadow:0 0 0 0 rgba(112,91,231,.42);transform:scale(.97)}
70%{box-shadow:0 0 0 13px rgba(112,91,231,0);transform:scale(1.015)}
100%{box-shadow:0 0 0 0 rgba(112,91,231,0);transform:scale(1)}}
button.tap,.btn.tap{animation:button-pop .38s ease-out}
button:focus-visible,.btn:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{
outline:3px solid rgba(79,70,229,.28);outline-offset:2px}
.go{background:linear-gradient(120deg,var(--ac),var(--ac2));border-color:transparent;color:#fff;
box-shadow:0 8px 20px rgba(91,85,231,.24)}
.go:hover{background:linear-gradient(120deg,#4b45d4,#8741b9);border-color:transparent;
box-shadow:0 11px 24px rgba(91,85,231,.3)}
.bad{color:var(--bad);border-color:#f2c7d1}.bad:hover{background:#fdf2f4}
.sm{padding:6px 10px;font-size:11.5px;border-radius:7px}
main{width:100%;max-width:1120px;flex:1;margin:0 auto;padding:48px 24px 72px}
.hero{position:relative;overflow:hidden;background:linear-gradient(155deg,var(--card) 55%,var(--soft));
border:1px solid rgba(224,223,239,.9);border-radius:24px;padding:36px;
max-width:560px;margin:0 auto;box-shadow:0 24px 60px -34px rgba(20,20,30,.28);
animation:appear .55s cubic-bezier(.2,.7,.3,1) both}
.hero:before{content:"";position:absolute;top:-105px;right:-85px;width:230px;height:230px;border-radius:50%;
background:radial-gradient(circle,rgba(156,77,204,.11),transparent 68%);pointer-events:none}
.hero>*{position:relative}
@keyframes appear{from{opacity:0;transform:translateY(16px) scale(.99)}to{opacity:1;transform:none}}
.kick{font-size:10px;font-weight:800;letter-spacing:.22em;text-transform:uppercase;color:var(--ac);margin-bottom:11px;text-align:center}
h1{font:400 32px/1.14 var(--serif);letter-spacing:-.02em;margin:0 0 9px;text-align:center}
h1 em{font-style:italic;color:var(--ac)}
.lead{color:var(--dim);font-size:13.5px;margin:0 0 24px;text-align:center}
.api-badge{display:inline-block;margin:-10px auto 12px;padding:5px 10px;border-radius:999px;
background:#eeecff;color:var(--ac);font-size:10px;font-weight:800;letter-spacing:.05em}
label{display:block;font-size:10px;font-weight:800;letter-spacing:.15em;text-transform:uppercase;color:var(--dim2);margin:16px 0 7px}
input,select{width:100%;padding:11px 13px;border-radius:9px;border:1px solid var(--ln2);background:var(--field);
color:var(--ink);font:inherit;font-size:14px;outline:none;transition:.14s}
input:focus,select:focus{border-color:var(--ac);box-shadow:0 0 0 3px rgba(79,70,229,.13);background:var(--card);
transform:translateY(-1px)}
input:hover,select:hover{border-color:var(--ac);box-shadow:0 5px 16px rgba(71,63,158,.08)}
.r{display:flex;gap:8px;align-items:center}.r>*{flex:1;min-width:0}.r>.a{flex:0 0 auto}
.err{color:var(--warn);font-size:12.5px;margin-top:14px;padding:10px 12px;background:#fffbeb;
border:1px solid #fde68a;border-radius:9px;word-break:break-word}
.note{color:var(--dim2);font-size:11.5px;margin:16px 0 0;line-height:1.65;text-align:center}
.note b{color:var(--dim)}
hr{border:0;border-top:1px solid var(--ln);margin:22px 0}
.card{max-width:900px;margin:0 auto;background:var(--card);border:1px solid var(--ln);border-radius:24px;
padding:34px;text-align:center;box-shadow:0 26px 70px -38px rgba(30,31,60,.34);animation:appear .5s both}
.card-top{display:flex;align-items:center;justify-content:space-between;gap:12px}
.provider{font-size:10px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--dim2)}
.inbox-intro{margin:0 0 15px;color:var(--dim);font-size:12px}
.tag{font-size:9.5px;font-weight:800;letter-spacing:.2em;text-transform:uppercase;color:var(--ok);
display:inline-flex;align-items:center;gap:6px;margin-bottom:12px}
.tag i{width:6px;height:6px;border-radius:50%;background:var(--ok);animation:ring 2s infinite}
@keyframes ring{70%{box-shadow:0 0 0 8px rgba(13,148,136,0)}100%{box-shadow:0 0 0 0 rgba(13,148,136,0)}}
.addr{font-family:var(--mono);font-size:clamp(14px,4.2vw,21px);font-weight:700;text-align:center;
border:1px dashed #c9c7e4;background:linear-gradient(120deg,var(--soft),var(--field));color:var(--ink);margin-bottom:16px}
.acts{display:flex;flex-wrap:wrap;gap:7px;justify-content:center}
.bar{display:flex;justify-content:space-between;margin:26px 0 10px;font-size:10px;font-weight:800;
letter-spacing:.18em;text-transform:uppercase;color:var(--dim2);max-width:720px;margin-left:auto;margin-right:auto}
.bar b{color:var(--ac);letter-spacing:0}
.list{background:var(--card);border:1px solid var(--ln);border-radius:14px;overflow:hidden;
max-width:720px;margin:0 auto;box-shadow:0 14px 36px -30px rgba(30,31,60,.3)}
.search{max-width:720px;margin:0 auto 10px}
.it{display:block;padding:13px 15px;border-bottom:1px solid #f0efe9;color:inherit;text-decoration:none;
border-left:3px solid transparent;transition:background .18s ease,border-color .18s ease,transform .18s ease;
animation:slide .35s both}
@keyframes slide{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.it:last-child{border-bottom:0}
.it:hover{background:#faf9ff;border-left-color:#8e88ef;transform:translateX(3px)}
.it:not(.read){background:linear-gradient(90deg,rgba(91,85,231,.035),transparent 70%)}
.it .f{display:flex;gap:6px;align-items:center;font-size:12.5px;font-weight:700;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.it .f i{width:5px;height:5px;border-radius:50%;background:var(--ac);flex:0 0 auto}
.it.read .f i{display:none}.it.read .f{font-weight:500;color:#54545e}
.it .s{font-size:12px;color:var(--dim);overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.it .t{font-size:10.5px;color:var(--dim2);margin-top:3px;font-family:var(--mono)}
.void{padding:46px 20px;text-align:center;color:var(--dim2);font-size:12.5px}
.void svg{width:34px;height:34px;margin-bottom:9px;opacity:.32}
.void b{display:block;color:var(--dim)}
.msg{max-width:900px;margin:0 auto;background:var(--card);border:1px solid var(--ln);border-radius:22px;padding:30px;
box-shadow:0 22px 55px -34px rgba(30,31,60,.28);animation:appear .4s both}
.msg h1{font:400 22px/1.3 var(--serif);text-align:left;margin:0 0 12px;word-break:break-word}
.meta{font-size:11.5px;color:var(--dim);line-height:1.8;background:var(--soft);border:1px solid var(--ln);
border-radius:9px;padding:9px 11px;margin-bottom:14px;word-break:break-all}
.meta b{color:var(--ink)}
.att{display:flex;justify-content:space-between;gap:9px;align-items:center;background:var(--soft);
border:1px solid var(--ln);border-radius:9px;padding:8px 10px;margin-bottom:6px;font-size:12px}
.att span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dim)}
iframe{width:100%;border:1px solid var(--ln);border-radius:10px;background:#fff;min-height:400px}
pre{margin:0;white-space:pre-wrap;word-break:break-word;background:var(--soft);border:1px solid var(--ln);
border-radius:9px;padding:13px;font:12px/1.7 var(--mono);color:#3a3a44}
footer{text-align:center;color:#9293a4;font-size:11px;padding:22px}
footer b{color:var(--dim)}
footer a{color:var(--ac);font-weight:700;text-decoration:none}footer a:hover{text-decoration:underline}
.theme-toggle{border-radius:999px;padding:8px 11px}
.auth-layout{width:100%;max-width:980px;margin:auto;display:grid;grid-template-columns:1fr .92fr;gap:18px;
align-items:stretch}
.welcome-panel{position:relative;overflow:hidden;min-height:440px;padding:40px;border-radius:26px;
background:linear-gradient(145deg,#5149d9,#7943ad 68%,#a54b9c);color:#fff;
box-shadow:0 28px 65px -36px rgba(67,49,150,.6);animation:appear .6s both;
transform:perspective(1200px) rotateX(var(--tilt-x,0deg)) rotateY(var(--tilt-y,0deg));
transition:transform .3s ease,box-shadow .3s ease;transform-style:preserve-3d}
.welcome-panel:after{content:"";position:absolute;width:300px;height:300px;right:-110px;bottom:-130px;
border:1px solid rgba(255,255,255,.22);border-radius:50%;box-shadow:0 0 0 32px rgba(255,255,255,.05),
0 0 0 72px rgba(255,255,255,.04)}
.welcome-panel>*{position:relative;z-index:1}
.welcome-mark{display:inline-flex;align-items:center;gap:8px;padding:7px 11px;border:1px solid rgba(255,255,255,.28);
border-radius:999px;background:rgba(255,255,255,.1);font-size:11px;font-weight:700;letter-spacing:.08em}
.welcome-panel h1{max-width:420px;margin:12px 0 10px;text-align:left;color:#fff;font-size:clamp(34px,4vw,48px)}
.welcome-panel p{max-width:380px;color:rgba(255,255,255,.8);font-size:14px}
.welcome-points{display:grid;gap:10px;margin-top:28px;color:rgba(255,255,255,.9);font-size:12px}
.auth-card,.profile-card{padding:30px;background:var(--card);border:1px solid var(--ln);border-radius:24px;
box-shadow:0 24px 60px -38px rgba(27,28,58,.28);animation:appear .65s .08s both;
transform:perspective(1200px) rotateX(var(--tilt-x,0deg)) rotateY(var(--tilt-y,0deg));
transition:transform .3s ease,box-shadow .3s ease;transform-style:preserve-3d}
.auth-card h2,.profile-card h2{margin:0 0 5px;font:600 23px/1.25 system-ui,sans-serif;letter-spacing:-.03em}
.auth-subtitle{margin:0 0 18px;color:var(--dim);font-size:12px}
.auth-tabs{display:grid;grid-template-columns:1fr 1fr;gap:4px;padding:4px;margin:0 0 18px;
border-radius:12px;background:var(--soft)}
.auth-tabs a{padding:8px;border-radius:9px;color:var(--dim);font-size:12px;font-weight:700;text-align:center;text-decoration:none}
.auth-tabs a.active{background:var(--card);color:var(--ink);box-shadow:0 2px 8px rgba(30,31,60,.08)}
.auth-card .go{width:100%;margin-top:20px;padding:11px}
.guest-form{margin-top:10px}
.guest-form button{width:100%;background:var(--soft)}
.account-note{margin:14px 0 0;padding:10px 12px;border:1px solid var(--ln);border-radius:11px;
background:var(--soft);color:var(--dim);font-size:11px}
.account-note a{color:var(--ac);font-weight:700;text-decoration:none}
.account-note a:hover{text-decoration:underline}
.mail-switch{max-width:720px;margin:16px auto 0;text-align:left}
.mail-switch label{margin:0 0 6px}
.mail-switch select{border-radius:12px}
.mailbox-count{float:right;color:var(--dim2);font-size:10px;font-weight:700}
.profile-card{max-width:620px;margin:0 auto}
.profile-avatar{width:92px;height:92px;display:grid;place-items:center;overflow:hidden;margin:0 auto 15px;
border:3px solid var(--card);border-radius:50%;background:linear-gradient(145deg,var(--ac),var(--ac2));
color:#fff;font-size:32px;font-weight:800;box-shadow:0 0 0 1px var(--ln),0 12px 25px rgba(91,85,231,.18)}
.profile-avatar img{width:100%;height:100%;object-fit:cover}
.profile-actions{display:grid;gap:10px;margin-top:20px}
.profile-actions button{width:100%}
.plan-badge{display:inline-block;padding:3px 7px;border-radius:999px;background:#fff2c7;
color:#805500;font-size:9px;font-weight:800;letter-spacing:.08em;text-transform:uppercase}
.admin-users{display:grid;gap:9px;margin-top:18px;text-align:left}
.admin-user{padding:13px;border:1px solid var(--ln);border-radius:12px;background:var(--soft)}
.admin-user-head{display:flex;justify-content:space-between;gap:10px;align-items:center}
.admin-user small{display:block;color:var(--dim);margin-top:4px}
.admin-user form{margin-top:10px}
.admin-user form button{width:100%}
.status-line{min-height:20px;margin-top:8px;color:var(--dim);font-size:11px}
.app-user{color:var(--dim);font-size:11px;font-weight:700}
.top-actions{display:flex;align-items:center;gap:8px}
.profile-avatar-mini{width:30px;height:30px;display:grid;place-items:center;overflow:hidden;
border-radius:50%;background:linear-gradient(145deg,var(--ac),var(--ac2));color:#fff;
font-size:12px;font-weight:800;text-decoration:none}
.profile-avatar-mini img{width:100%;height:100%;object-fit:cover}
.logout-form{margin:0}
.logout-form button{padding:7px 11px;font-size:11px}
.top-nav{display:flex;gap:6px;align-items:center}
.top-nav .btn{padding:7px 9px;font-size:11px}
.mail-notice{max-width:720px;margin:14px auto 0;padding:10px 13px;border:1px solid var(--ln);
border-radius:12px;background:var(--soft);color:var(--dim);font-size:11px}
.mail-notice strong{color:var(--ink)}
.compose-form{text-align:left;margin-top:18px}
.compose-form textarea{width:100%;min-height:180px;padding:12px;border:1px solid var(--ln2);
border-radius:10px;background:var(--field);color:var(--ink);font:inherit;resize:vertical}
.compose-form .go{width:100%;margin-top:16px}
.sent-item{padding:15px 17px;border-bottom:1px solid var(--ln);text-align:left}
.sent-item:last-child{border-bottom:0}
.sent-item summary{cursor:pointer;font-size:13px;font-weight:700}
.sent-item p{margin:7px 0;color:var(--dim);font-size:12px}
.sent-item pre{margin-top:8px}
.chat-log{height:min(52vh,520px);min-height:250px;overflow:auto;padding:14px;
border:1px solid var(--ln);border-radius:14px;background:var(--soft);text-align:left}
.chat-row{display:flex;margin:8px 0}
.chat-row{animation:appear .24s cubic-bezier(.2,.8,.2,1) both}
.chat-row.mine{justify-content:flex-end}
.chat-bubble{max-width:82%;padding:9px 12px;border:1px solid var(--ln);
border-radius:14px;background:var(--card);overflow-wrap:anywhere}
.chat-row.mine .chat-bubble{background:linear-gradient(130deg,var(--ac),var(--ac2));color:#fff;border:0}
.chat-bubble b{display:block;font-size:10px;opacity:.8}
.chat-bubble p{margin:3px 0;font-size:13px;white-space:pre-wrap}
.chat-bubble time{font-size:9px;opacity:.7}
.chat-image{display:block;max-width:min(100%,360px);max-height:360px;margin-top:8px;
border-radius:10px;object-fit:contain}
.beta{display:inline-block;margin-left:6px;padding:2px 7px;border-radius:999px;
background:#fff2c7;color:#805500;font-size:9px;font-weight:800;letter-spacing:.08em}
.group-layout{display:grid;grid-template-columns:minmax(190px,.72fr) minmax(0,1.8fr);gap:14px;
max-width:980px;margin:0 auto}
.group-panel,.group-chat{min-width:0;padding:20px;background:var(--card);border:1px solid var(--ln);
border-radius:18px;box-shadow:0 18px 48px -36px rgba(30,31,60,.3)}
.group-link{display:block;padding:10px 12px;margin:7px 0;border:1px solid var(--ln);
border-radius:10px;color:inherit;text-decoration:none}
.group-link.active{border-color:var(--ac);background:var(--soft)}
.group-link small{display:block;color:var(--dim)}
.group-members{margin:10px 0;color:var(--dim);font-size:11px}
.group-tools{display:grid;gap:8px;margin:10px 0}
.group-tools input{margin:0}
.group-chat .chat-log{height:52vh}
.sync-diagnostic{max-width:720px;margin:12px auto;color:var(--dim);font-size:11px}
.sync-diagnostic summary{cursor:pointer}
.profile-edit{margin-top:16px;text-align:left}
.profile-edit textarea{width:100%;min-height:90px;padding:11px;border:1px solid var(--ln2);
border-radius:9px;background:var(--field);color:var(--ink);font:inherit;resize:vertical}
.chat-send{display:flex;gap:8px;margin-top:12px;align-items:flex-end}
.chat-send textarea{flex:1;min-width:0;min-height:48px;max-height:140px;padding:10px;
border:1px solid var(--ln2);border-radius:10px;background:var(--field);color:var(--ink);font:inherit;resize:vertical}
.chat-send button{flex:0 0 auto}
.hero-scene{height:170px;max-width:390px;margin:9px auto 10px;position:relative;perspective:850px;
transform-style:preserve-3d;isolation:isolate}
.scene-orbit{position:absolute;left:50%;top:50%;width:205px;height:115px;border:1px solid rgba(255,255,255,.3);
border-radius:50%;transform:translate(-50%,-50%) rotateX(66deg) rotateZ(-20deg);
box-shadow:0 0 26px rgba(255,255,255,.09);animation:orbit-turn 12s linear infinite}
.scene-orbit.orbit-two{width:165px;height:145px;transform:translate(-50%,-50%) rotateX(70deg) rotateZ(50deg);
animation-duration:16s;animation-direction:reverse;opacity:.65}
@keyframes orbit-turn{to{rotate:1 1 1 360deg}}
.scene-mail{position:absolute;left:50%;top:49%;width:126px;height:88px;transform-style:preserve-3d;
transform:translate(-50%,-50%) rotateX(14deg) rotateY(-19deg) rotateZ(-6deg);
animation:mail-float 4.8s ease-in-out infinite;filter:drop-shadow(0 22px 18px rgba(34,17,75,.32))}
@keyframes mail-float{0%,100%{translate:0 3px;rotate:-2deg}50%{translate:0 -12px;rotate:2deg}}
.scene-paper{position:absolute;left:13px;top:-20px;width:100px;height:67px;border:1px solid rgba(91,75,170,.14);
border-radius:9px;background:linear-gradient(180deg,#fff,#eae8ff);box-shadow:0 8px 18px rgba(40,25,100,.16);
transform:translateZ(-8px);animation:paper-rise 4.8s ease-in-out infinite}
@keyframes paper-rise{0%,100%{translate:0 6px}50%{translate:0 -4px}}
.scene-envelope{position:absolute;inset:0;border:1px solid rgba(255,255,255,.75);border-radius:15px;
background:linear-gradient(145deg,#fff 0%,#e5e2ff 100%);box-shadow:inset 0 1px 5px rgba(255,255,255,.8)}
.scene-envelope:before,.scene-envelope:after{content:"";position:absolute;inset:0;border-radius:14px}
.scene-envelope:before{background:linear-gradient(145deg,transparent 49%,#c9c4fa 50% 100%);
clip-path:polygon(0 0,50% 55%,100% 0,100% 100%,0 100%)}
.scene-envelope:after{background:linear-gradient(35deg,#f5f4ff 48%,transparent 49%),
linear-gradient(-35deg,#e1defe 48%,transparent 49%);clip-path:polygon(0 100%,50% 46%,100% 100%)}
.scene-spark{position:absolute;z-index:2;right:-21px;top:-21px;color:#fff4af;font-size:23px;
text-shadow:0 0 18px rgba(255,244,175,.9);animation:sparkle 2s ease-in-out infinite}
@keyframes sparkle{50%{transform:scale(.7) rotate(45deg);opacity:.55}}
.scene-chip{position:absolute;padding:5px 9px;border:1px solid rgba(255,255,255,.25);border-radius:999px;
background:rgba(255,255,255,.14);backdrop-filter:blur(8px);font-size:8px;font-weight:800;letter-spacing:.11em;
box-shadow:0 9px 22px rgba(40,20,90,.13);animation:chip-drift 5s ease-in-out infinite}
.chip-left{left:2px;top:32px;transform:translateZ(32px) rotate(-8deg)}
.chip-right{right:1px;bottom:22px;transform:translateZ(44px) rotate(7deg);animation-delay:-2.3s}
@keyframes chip-drift{50%{translate:0 -8px}}
.route-veil{position:fixed;inset:0;z-index:100;pointer-events:none;opacity:0;overflow:hidden;
background:radial-gradient(ellipse at 50% 60%,rgba(102,84,232,.23),rgba(99,64,170,.08) 48%,transparent 75%);
transform:perspective(700px) rotateX(8deg) scale(.94);transition:opacity .16s ease,transform .22s ease}
.route-veil i{position:absolute;width:18vw;height:18vw;min-width:120px;min-height:120px;border:1px solid rgba(114,91,226,.25);
border-radius:35%;left:50%;top:50%;transform:translate(-50%,-50%) rotate(35deg);animation:veil-orbit 2.4s linear infinite}
.route-veil i:nth-child(2){width:28vw;height:28vw;animation-direction:reverse;animation-duration:3.2s}
.route-veil i:nth-child(3){width:40vw;height:40vw;animation-duration:4s;opacity:.55}
@keyframes veil-orbit{to{rotate:395deg}}
body.leaving .route-veil{opacity:1;transform:perspective(700px) rotateX(0) scale(1)}
[data-tilt]{transform:perspective(1200px) rotateX(var(--tilt-x,0deg)) rotateY(var(--tilt-y,0deg));
transform-style:preserve-3d;transition:transform .28s cubic-bezier(.2,.8,.2,1)}
@media(max-width:600px){header{padding:12px 16px}main{padding:26px 14px 48px}
.hero,.card,.msg{padding:22px;border-radius:18px}h1{font-size:27px}
.card-top{align-items:flex-start;flex-direction:column;gap:2px}.acts{gap:8px}.acts button,.acts .btn{flex:1}
.bar,.list,.search{max-width:100%}.auth-layout{grid-template-columns:1fr;gap:12px}
.welcome-panel{min-height:0;padding:26px;border-radius:19px}.welcome-panel h1{margin:10px 0;font-size:33px}
.hero-scene{height:145px}.scene-mail{scale:.86}
.welcome-points{display:none}.auth-card,.profile-card{padding:22px;border-radius:19px}
header .app-user,.top-actions>.btn,.top-actions .logout-form{display:none}.top-actions{gap:5px}
.top-nav{flex:1;min-width:0;justify-content:flex-end;gap:4px;overflow:hidden}
.top-nav .btn{padding:5px 7px;font-size:10px}
.top-nav .btn[href='/vip'],.top-nav .btn[href='/admin']{display:none}
.group-layout{grid-template-columns:1fr}.group-panel,.group-chat{padding:15px}
.chat-send{align-items:stretch}.chat-send button{padding:8px}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;scroll-behavior:auto!important;
transition:none!important}.route-veil{display:none}}
"""


def head(title, refresh=False, theme="light", user=None):
    out = ("<!DOCTYPE html><html lang=fr><head><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1'>"
           + "<title>" + E(title) + "</title><style>" + CSS + "</style></head><body data-theme='"
           + E(theme) + "'><header><a class=wm href='/' aria-label='TempMail, accueil'>"
           "<span class=sq><svg viewBox='0 0 24 24' fill=none stroke=#fff stroke-width=2.2 "
           "stroke-linecap=round stroke-linejoin=round><rect x=2.5 y=6 width=19 height=13 rx='3'/>"
           "<path d='m3.5 8 8.5 6 8.5-6M18.5 2.5v3m-1.5-1.5h3' stroke-width=1.8/>"
           "</svg></span>TempMail</a>"
           "<div class=sp></div>")
    if user:
        out += ("<nav class=top-nav aria-label='Navigation principale'>"
                "<a class='btn sm' href='/compose'>Écrire</a>"
                "<a class='btn sm' href='/chat'>Chat</a>"
                "<a class='btn sm' href='/groups'>Groupes <span class=beta>BETA</span></a>"
                "<a class='btn sm' href='/vip'>VIP</a>")
        if user.get("is_admin"):
            out += "<a class='btn sm' href='/admin'>Admin</a>"
        out += "</nav>"
        display_name = user.get("display_name") or user.get("username") or "U"
        initial = E(display_name[:1].upper())
        logout_confirm = (" onsubmit=\"return confirm('En mode invité, quitter supprimera vos boîtes et "
                          "messages locaux. Continuer ?')\"" if user.get("mode") == "guest" else "")
        out += ("<div class=top-actions><a class=profile-avatar-mini href='/profile' "
                "data-initial='" + initial + "' aria-label='Profil'>"
                + (("<img src='/avatar' alt='Photo de profil'>") if user.get("avatar_type") else initial)
                + "</a><span class=app-user>" + E(display_name) + "</span>"
                + ("<span class=plan-badge>Premium</span>" if user.get("is_premium") else "")
                + "<a class='btn sm' href='/profile'>Profil</a>"
                "<form class=logout-form method=post action=/logout" + logout_confirm + ">"
                "<button type=submit>Déconnexion</button></form></div>")
    out += "<button class='theme-toggle' type=button onclick='toggleTheme()' aria-label='Changer de thème'>◐</button></header>"
    return out


def foot():
    return ("<div class=route-veil aria-hidden=true><i></i><i></i><i></i></div>"
            "<footer>TempMail <span aria-hidden=true>✦</span> Créé par <b>Supazz</b></footer><script>"
            "function copyAddress(button){var input=document.querySelector('.addr');if(!input)return;"
            "var label=button.textContent;var reset=function(){button.textContent=label;};"
            "var fallback=function(){input.focus();input.select();button.textContent='Sélectionné : Ctrl+C';"
            "setTimeout(reset,2200);};"
            "if(navigator.clipboard&&navigator.clipboard.writeText){"
            "navigator.clipboard.writeText(input.value).then(function(){button.textContent='Copié !';"
            "setTimeout(reset,1600);},fallback);}else{fallback();}}"
            "function toggleTheme(){var body=document.body;var theme=body.dataset.theme==='dark'?'light':'dark';"
            "body.dataset.theme=theme;try{localStorage.setItem('tempmail-theme',theme);}catch(e){}"
            "fetch('/theme',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},"
            "body:'theme='+theme}).catch(function(){});}"
            "try{var savedTheme=localStorage.getItem('tempmail-theme');"
            "if(savedTheme==='light'||savedTheme==='dark')document.body.dataset.theme=savedTheme;}catch(e){}"
            "function showAvatar(src){document.querySelectorAll('.profile-avatar,.profile-avatar-mini').forEach(function(box){"
            "box.textContent='';var image=document.createElement('img');image.src=src;image.alt='Photo de profil';"
            "box.appendChild(image);});}"
            "function removeAvatar(){document.querySelectorAll('.profile-avatar,.profile-avatar-mini').forEach(function(box){"
            "box.textContent=box.dataset.initial||'U';});}"
            "function uploadAvatar(input){var file=input.files&&input.files[0];var status=document.getElementById('avatar-status');"
            "if(!file)return;if(file.size>1048576){status.textContent='Image trop lourde (1 Mo maximum).';return;}"
            "if(['image/jpeg','image/png','image/webp'].indexOf(file.type)<0){"
            "status.textContent='Formats acceptés : JPG, PNG ou WebP.';return;}"
            "var reader=new FileReader();reader.onload=function(){fetch('/avatar',{method:'POST',"
            "headers:{'Content-Type':'application/json'},body:JSON.stringify({type:file.type,data:reader.result.split(',')[1]})})"
            ".then(function(r){if(!r.ok)throw new Error('upload');return r.json();})"
            ".then(function(){showAvatar('/avatar?t='+Date.now());status.textContent='Photo mise à jour.';})"
            ".catch(function(){status.textContent='Impossible de mettre la photo à jour.';});};"
            "reader.onerror=function(){status.textContent='Lecture de la photo impossible.';};reader.readAsDataURL(file);}"
            "function deleteAvatar(){fetch('/avatar/delete',{method:'POST',headers:{'Accept':'application/json'}})"
            ".then(function(r){if(!r.ok)throw new Error('delete');removeAvatar();}).catch(function(){"
            "var status=document.getElementById('avatar-status');if(status)status.textContent='Suppression impossible.';});}"
            "var reduceMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;"
            "document.addEventListener('click',function(event){"
            "var control=event.target.closest('button,.btn');"
            "if(control&&!control.disabled){control.classList.remove('tap');void control.offsetWidth;"
            "control.classList.add('tap');window.setTimeout(function(){control.classList.remove('tap');},420);}"
            "var link=event.target.closest('a[href]');"
            "if(!link||reduceMotion||event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||"
            "event.shiftKey||event.altKey||link.target||link.hasAttribute('download'))return;"
            "var next=new URL(link.href,location.href);"
            "if(next.origin!==location.origin||next.href===location.href)return;"
            "event.preventDefault();document.body.classList.add('leaving');"
            "window.setTimeout(function(){location.href=next.href;},210);});"
            "if(!reduceMotion&&window.matchMedia('(pointer:fine)').matches){"
            "document.querySelectorAll('.welcome-panel,.auth-card,.card,.profile-card,.msg').forEach(function(surface){"
            "surface.setAttribute('data-tilt','');"
            "surface.addEventListener('pointermove',function(event){var box=surface.getBoundingClientRect();"
            "var x=(event.clientX-box.left)/box.width-.5;var y=(event.clientY-box.top)/box.height-.5;"
            "surface.style.setProperty('--tilt-x',(-y*3.2).toFixed(2)+'deg');"
            "surface.style.setProperty('--tilt-y',(x*4.2).toFixed(2)+'deg');});"
            "surface.addEventListener('pointerleave',function(){surface.style.setProperty('--tilt-x','0deg');"
            "surface.style.setProperty('--tilt-y','0deg');});});}"
            "</script></body></html>")


def page_auth(err="", view="login", has_legacy=False):
    registering = view == "register"
    title = "Créer un compte" if registering else "Connexion"
    out = head("Welcome to TempMail")
    out += ("<main><section class=auth-layout><div class=welcome-panel>"
            "<span class=welcome-mark>TA BOÎTE, TON ESPACE</span>"
            "<div class=hero-scene aria-hidden=true><div class=scene-orbit orbit-one></div>"
            "<div class=scene-orbit orbit-two></div><div class=scene-mail>"
            "<div class=scene-paper></div><div class=scene-envelope></div>"
            "<span class=scene-spark>✦</span></div>"
            "<span class='scene-chip chip-left'>NOUVEAU MESSAGE</span>"
            "<span class='scene-chip chip-right'>✦ PRÊT</span></div>"
            "<h1>Welcome to TempMail</h1>"
            "<p>Une boîte claire, rapide et toujours à portée de main.</p>"
            "<div class=welcome-points><span>✦ Jusqu'à 5 adresses gratuites</span>"
            "<span>✦ Jusqu'à 20 adresses avec VIP</span>"
            "<span>✦ Passe d'une boîte à l'autre en un clic</span>"
            "<span>✦ Réception, envoi et chat réunis</span></div></div>"
            "<div class=auth-card><div class=auth-tabs>"
            "<a class='%s' href='/?mode=login'>Connexion</a>"
            "<a class='%s' href='/?mode=register'>Créer un compte</a></div>"
            "<h2>%s</h2>" % ("" if registering else "active", "active" if registering else "", title))
    out += ("<p class=auth-subtitle>%s</p>" %
            ("Choisis un identifiant et un mot de passe." if registering
             else "Retrouve tes boîtes ou continue en invité."))
    if err:
        out += "<div class=err role=alert>" + E(err) + "</div>"
    if registering:
        out += ("<form method=post action=/register><label for=username>Identifiant</label>"
                "<input id=username name=username required minlength=3 maxlength=30 "
                "pattern='[A-Za-z0-9._\\-]+' autocomplete=username>"
                "<label for=password>Mot de passe</label>"
                "<input id=password name=password type=password required minlength=8 maxlength=128 "
                "autocomplete=new-password>"
                "<button class=go type=submit>Créer mon compte</button></form>")
    else:
        out += ("<form method=post action=/login><label for=username>Identifiant</label>"
                "<input id=username name=username required autocomplete=username>"
                "<label for=password>Mot de passe</label>"
                "<input id=password name=password type=password required autocomplete=current-password>"
                "<button class=go type=submit>Se connecter</button></form>")
    out += ("<form class=guest-form method=post action=/guest>"
            "<button type=submit>Continuer en invité</button></form>")
    if has_legacy:
        out += ("<form class=guest-form method=post action=/continue>"
                "<button type=submit>Reprendre mes anciennes boîtes</button></form>")
    out += ("<p class=account-note>Crée un compte ou continue en invité. "
            "Le chat est réservé aux personnes qui utilisent TempMail.</p>"
            "</div></section></main>" + foot())
    return out


def page_profile(user, error=""):
    theme = user.get("theme") or "light"
    display_name = user.get("display_name") or user.get("username") or "Utilisateur"
    if user.get("avatar_type"):
        avatar = "<img src='/avatar' alt='Photo de profil'>"
    else:
        avatar = E(display_name[:1].upper())
    mode = "Compte local" if user.get("mode") == "account" else "Mode invité"
    discord_url = discord_invite_url()
    vip_action = ("<a class='btn go' href='" + E(discord_url)
                  + "' target=_blank rel='noopener noreferrer'>Rejoindre Discord pour VIP</a>"
                  if discord_url else
                  "<span class=account-note>Lien d’achat à ajouter dans TEMPMAIL_DISCORD_URL.</span>")
    vip_status = ("VIP actif · jusqu’à 20 adresses" if user.get("is_premium")
                  else "VIP en bêta · jusqu’à 20 adresses et avantages à venir")
    return (head("Profil TempMail", theme=theme, user=user)
            + "<main><section class=profile-card><div class=kick>mon espace</div>"
            "<div class=profile-avatar data-initial='" + E(display_name[:1].upper()) + "'>"
            + avatar + "</div>"
            "<h2 style='text-align:center'>" + E(display_name) + "</h2>"
            "<p class=auth-subtitle style='text-align:center'>" + mode + "</p>"
            + ("<div class=err role=alert>" + E(error) + "</div>" if error else "")
            + "<form id=profile-edit class=profile-edit method=post action=/profile>"
            "<label for=display-name>Nom affiché</label>"
            "<input id=display-name name=display_name maxlength=40 required value='" + E(display_name) + "'>"
            "<label for=profile-bio>Bio</label>"
            "<textarea id=profile-bio name=bio maxlength=240 placeholder='Quelques mots sur toi…'>"
            + E(user.get("bio") or "") + "</textarea>"
            "<button class=go type=submit>Enregistrer le profil</button>"
            "<div id=profile-status class=status-line role=status aria-live=polite></div></form>"
            "<div class=profile-actions><label for=avatar-file>Photo de profil (JPG, PNG ou WebP · 1 Mo max.)</label>"
            "<input id=avatar-file type=file accept='image/jpeg,image/png,image/webp' "
            "onchange='uploadAvatar(this)'>"
            "<button type=button class=sm onclick='deleteAvatar()'>Supprimer la photo</button>"
            "<div id=avatar-status class=status-line role=status aria-live=polite></div>"
            "<a class='btn' href='/inbox'>Retour aux boîtes mail</a>"
            "<a class='btn' href='/vip'>Voir les offres VIP</a>"
            + ("<a class='btn' href='/admin'>Administration</a>" if user.get("is_admin") else "")
            + "</div>"
            "<section class=mail-notice><strong>" + E(vip_status) + "</strong><br>"
            "Les groupes et photos sont gratuits pendant la bêta.<br>" + vip_action + "</section>"
            "</section></main><script>(function(){var form=document.getElementById('profile-edit');"
            "var status=document.getElementById('profile-status');form.addEventListener('submit',function(e){"
            "e.preventDefault();var button=form.querySelector('button');button.disabled=true;"
            "fetch('/profile',{method:'POST',headers:{'Accept':'application/json',"
            "'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams(new FormData(form))})"
            ".then(function(r){return r.json().then(function(data){if(!r.ok)throw new Error(data.error||'Échec.');"
            "return data;});}).then(function(){status.textContent='Profil enregistré.';})"
            ".then(function(){var name=form.elements.display_name.value.trim();"
            "var heading=document.querySelector('.profile-card h2');if(heading)heading.textContent=name;"
            "var appUser=document.querySelector('.app-user');if(appUser)appUser.textContent=name;"
            "document.querySelectorAll('.profile-avatar,.profile-avatar-mini').forEach(function(box){"
            "if(!box.querySelector('img'))box.dataset.initial=name.slice(0,1).toUpperCase();});})"
            ".catch(function(e){status.textContent=e.message;}).finally(function(){button.disabled=false;});"
            "});})();</script>" + foot())


def page_vip(user):
    discord_url = discord_invite_url()
    action = ("<a class='btn go' href='" + E(discord_url)
              + "' target=_blank rel='noopener noreferrer'>Voir les offres sur Discord</a>"
              if discord_url else
              "<p class=account-note>Le lien Discord sera ajouté prochainement.</p>")
    status = "Tu as déjà l’accès VIP." if user.get("is_premium") else (
        "L’accès VIP est activé manuellement après confirmation sur Discord.")
    return (head("VIP TempMail", theme=user.get("theme") or "light", user=user)
            + "<main><section class=profile-card><div class=kick>offres communautaires</div>"
            "<h1>VIP <span class=beta>BETA</span></h1>"
            "<p class=lead>Jusqu’à 20 adresses temporaires, salons VIP et profil personnalisé. "
            "Les groupes et photos restent gratuits "
            "pendant la bêta.</p><div class=mail-notice>" + E(status) + "</div>"
            + action + "<p class=account-note><a href='/profile'>Retour au profil</a></p>"
            "</section></main>" + foot())


def page_admin(user, users, error="", notice=""):
    out = head("Administration TempMail", theme=user.get("theme") or "light", user=user)
    out += ("<main><section class=profile-card><div class=kick>administration</div>"
            "<h1>Gérer les comptes</h1>"
            "<p class=lead>Crée des comptes et active ou désactive leur accès Premium.</p>")
    if error:
        out += "<div class=err role=alert>" + E(error) + "</div>"
    if notice:
        out += "<div class=mail-notice role=status>" + E(notice) + "</div>"
    out += ("<form method=post action=/admin/users/create class=compose-form>"
            "<h2>Ajouter un compte</h2>"
            "<label for=admin-username>Identifiant</label>"
            "<input id=admin-username name=username required minlength=3 maxlength=30 "
            "pattern='[A-Za-z0-9._\\-]+' autocomplete=off>"
            "<label for=admin-password>Mot de passe temporaire</label>"
            "<input id=admin-password name=password type=password required minlength=8 maxlength=128 "
            "autocomplete=new-password>"
            "<button class=go type=submit>Créer le compte</button></form>"
            "<h2 style='margin-top:28px'>Comptes existants</h2><div class=admin-users>")
    for member in users:
        status = "Administrateur" if member["is_admin"] else (
            "Premium" if member["is_premium"] else "Gratuit")
        out += ("<article class=admin-user><div class=admin-user-head><strong>%s</strong>"
                "<span class=plan-badge>%s</span></div>"
                "<small>%s · %d adresse(s)</small>"
                % (E(member["username"]), E(status),
                   "Compte" if member["mode"] == "account" else "Invité",
                   member["mailbox_count"]))
        if not member["is_admin"] and member["mode"] == "account":
            action = "0" if member["is_premium"] else "1"
            label = "Retirer Premium" if member["is_premium"] else "Activer Premium"
            out += ("<form method=post action=/admin/users/premium>"
                    "<input type=hidden name=user_id value='%d'>"
                    "<input type=hidden name=enabled value='%s'>"
                    "<button class=sm type=submit>%s</button></form>"
                    % (member["id"], action, label))
        out += "</article>"
    out += ("</div><p class=account-note>Les comptes gratuits peuvent créer 5 adresses ; "
            "les comptes VIP peuvent en créer jusqu'à 20.</p>"
            "</section></main>")
    return out + foot()


def page_mailbox_setup(user, notice=""):
    message = notice or user.get("last_error") or (
        "Votre compte est prêt. Créez vos adresses pour commencer à recevoir des messages.")
    return (head("Préparer vos boîtes", theme=user.get("theme") or "light", user=user)
            + "<main><section class=profile-card><div class=kick>compte prêt</div>"
            "<h1>Vos boîtes mail</h1>"
            "<p class=lead>Votre compte est créé, mais vos adresses ne sont pas encore prêtes.</p>"
            "<div class=err role=alert>" + E(message) + "</div>"
            "<p class=account-note>Le service limite parfois les créations. Attendez un peu, puis réessayez.</p>"
            "<form method=post action=/create-mailboxes class=profile-actions>"
            "<button class=go type=submit>Réessayer la création des adresses</button></form>"
            "</section></main>" + foot())


def page_compose(user, boxes, error="", values=None):
    values = values or {}
    try:
        config = smtp_config()
        config_error = ""
    except Fail as e:
        config, config_error = None, str(e)
    if not boxes:
        return page_mailbox_setup(user)
    reply_to = values.get("reply_to") or boxes[0]["address"]
    out = head("Envoyer un e-mail", theme=user.get("theme") or "light", user=user)
    out += ("<main><section class=profile-card><div class=kick>nouveau message</div>"
            "<h1>Envoyer un e-mail</h1>"
            "<p class=lead>Les messages vers les comptes TempMail de ce service sont livrés "
            "directement. Les réponses arrivent sur la boîte sélectionnée.</p>")
    if error:
        out += "<div class=err role=alert>" + E(error) + "</div>"
    if config:
        out += ("<div class=mail-notice>Envoi interne automatique · expéditeur externe : "
                "<strong>" + E(config["sender"]) + "</strong></div>")
    out += "<form id=compose-form class=compose-form method=post action=/send>"
    out += "<label for=reply_to>Adresse de réponse</label><select id=reply_to name=reply_to>"
    for box in boxes:
        selected = " selected" if box["address"] == reply_to else ""
        out += "<option value='%s'%s>%s</option>" % (
            E(box["address"]), selected, E(box["address"]))
    out += ("</select><label for=to_addr>Destinataire</label>"
            "<input id=to_addr name=to_addr type=email maxlength=254 required value='"
            + E(values.get("to_addr", "")) + "' placeholder='nom@exemple.com'>"
            "<label for=subject>Objet</label>"
            "<input id=subject name=subject maxlength=200 required value='"
            + E(values.get("subject", "")) + "'>"
            "<label for=body>Message (texte, 20 000 caractères maximum)</label>"
            "<textarea id=body name=body maxlength=20000 required>"
            + E(values.get("body", "")) + "</textarea>"
            + "<button class=go type=submit>Envoyer</button>"
            + "</form><div id=send-status class=status-line role=status aria-live=polite></div>"
            "<p class=account-note><a href='/sent'>Voir les messages envoyés</a></p>"
            "</section></main>")
    return (out + "<script>(function(){var form=document.getElementById('compose-form');"
            "var status=document.getElementById('send-status');form.addEventListener('submit',function(e){"
            "e.preventDefault();var button=form.querySelector('button');button.disabled=true;"
            "status.textContent='Envoi…';fetch('/send',{method:'POST',headers:{'Accept':'application/json'},"
            "body:new URLSearchParams(new FormData(form))}).then(function(r){return r.json().then(function(data){"
            "if(!r.ok)throw new Error(data.error||'Échec de l’envoi.');return data;});})"
            ".then(function(data){status.textContent=data.message||'Message envoyé.';"
            "form.elements.to_addr.value='';form.elements.subject.value='';form.elements.body.value='';})"
            ".catch(function(e){status.textContent=e.message;}).finally(function(){button.disabled=false;});"
            "});})();</script>" + foot())


def page_sent(user, messages, notice=""):
    out = head("Messages envoyés", theme=user.get("theme") or "light", user=user)
    out += ("<main><section class=profile-card><div class=kick>historique</div>"
            "<h1>Messages envoyés</h1>"
            "<p class=lead>Les messages envoyés par SMTP ou livrés aux comptes TempMail apparaissent ici.</p>")
    if notice:
        out += "<div class=mail-notice role=status>" + E(notice) + "</div>"
    if not messages:
        out += "<div class=void><b>Aucun message envoyé</b>Les messages transmis apparaîtront ici.</div>"
    else:
        out += "<div class=list>"
        for message in messages:
            out += ("<details class=sent-item><summary>À %s · %s</summary>"
                    "<p>Réponse à : %s · %s</p><pre>%s</pre></details>"
                    % (E(message["to_addr"]), E(message["subject"]), E(message["reply_to"]),
                       E(time.strftime("%Y-%m-%d %H:%M", time.localtime(message["created"]))),
                       E(message["body"])))
        out += "</div>"
    out += "<p class=account-note><a href='/compose'>Écrire un e-mail</a></p></section></main>"
    return out + foot()


def page_chat(user, peer=None, peers=None, error=""):
    peers = peers or []
    out = head("Chat TempMail", theme=user.get("theme") or "light", user=user)
    out += ("<main><section class=profile-card><div class=kick>chat interne</div>"
            "<h1>Chat en direct</h1>"
            "<p class=lead>Échange des messages avec les comptes TempMail associés à une adresse.</p>")
    if error:
        out += "<div class=err role=alert>" + E(error) + "</div>"
    if not peer:
        out += ("<form method=get action=/chat class=compose-form>"
                "<label for=with>Adresse TempMail de la personne</label>"
                "<input id=with name=with type=email maxlength=254 required "
                "placeholder='personne@domaine.com'>"
                "<button class=go type=submit>Ouvrir la conversation</button></form>")
        if peers:
            out += "<h2>Conversations récentes</h2><div class=list>"
            for item in peers:
                out += ("<a class=it href='/chat?with=%s'><div class=f>%s</div>"
                        "<div class=s>%s</div></a>"
                        % (urllib.parse.quote(item["address"], safe=""),
                           E(item["username"]), E(item["address"])))
            out += "</div>"
    else:
        out += ("<p class=mail-notice>Conversation avec <strong>" + E(peer["username"])
                + "</strong> · " + E(peer["address"]) + "</p>"
                "<div id=chat-log class=chat-log data-peer='" + E(peer["address"])
                + "' aria-live=polite><div class=void>Chargement de la conversation…</div></div>"
                "<div id=chat-error class=status-line role=status aria-live=polite></div>"
                "<form id=chat-send class=chat-send>"
                "<textarea id=chat-body maxlength=2000 required "
                "placeholder='Écris un message…'></textarea>"
                "<button class=go type=submit>Envoyer</button></form>"
                "<noscript>Le chat nécessite JavaScript pour actualiser les messages.</noscript>")
        out += ("<script>(function(){var log=document.getElementById('chat-log');"
                "var peer=log.dataset.peer;var last=0;var error=document.getElementById('chat-error');"
                "function render(items){items.forEach(function(m){if(m.id<=last)return;"
                "var row=document.createElement('div');row.className='chat-row'+(m.mine?' mine':'');"
                "var bubble=document.createElement('div');bubble.className='chat-bubble';"
                "var sender=document.createElement('b');sender.textContent=m.mine?'Vous':m.sender;"
                "var body=document.createElement('p');body.textContent=m.body;"
                "var when=document.createElement('time');when.textContent=m.time;"
                "bubble.appendChild(sender);bubble.appendChild(body);bubble.appendChild(when);"
                "row.appendChild(bubble);log.appendChild(row);last=m.id;});"
                "if(items.length&&log.querySelector('.void'))log.querySelector('.void').remove();"
                "if(!items.length&&last===0&&log.querySelector('.void'))"
                "log.querySelector('.void').textContent='Aucun message pour le moment.';"
                "log.scrollTop=log.scrollHeight;}"
                "function refresh(){fetch('/api/chat/messages?with='+encodeURIComponent(peer)+'&after='+last,"
                "{cache:'no-store'}).then(function(r){if(!r.ok)throw new Error('Conversation indisponible.');"
                "return r.json();}).then(function(data){render(data.messages||[]);error.textContent='';})"
                ".catch(function(e){error.textContent=e.message;});}"
                "document.getElementById('chat-send').addEventListener('submit',function(e){e.preventDefault();"
                "var button=this.querySelector('button');var body=document.getElementById('chat-body');"
                "button.disabled=true;fetch('/api/chat/send',{method:'POST',"
                "headers:{'Content-Type':'application/x-www-form-urlencoded'},"
                "body:new URLSearchParams({with:peer,body:body.value})}).then(function(r){return r.json().then("
                "function(data){if(!r.ok)throw new Error(data.error||'Envoi impossible.');return data;});})"
                ".then(function(){body.value='';error.textContent='';refresh();})"
                ".catch(function(e){error.textContent=e.message;}).finally(function(){button.disabled=false;});});"
                "refresh();setInterval(refresh,2000);})();</script>")
    out += "</section></main>" + foot()
    return out


def page_groups(user, groups, active_group=None, error=""):
    out = head("Groupes TempMail", theme=user.get("theme") or "light", user=user)
    out += ("<main><div class=kick>discussion communautaire <span class=beta>BETA · GRATUIT</span></div>"
            "<h1>Groupes</h1><p class=lead>Discute et partage des photos. "
            "Le vocal se passe sur Discord.</p>")
    if error:
        out += "<div class=err role=alert>" + E(error) + "</div>"
    out += "<div class=group-layout><aside class=group-panel><h2>Mes groupes</h2>"
    for group in groups:
        active = " active" if active_group and group["id"] == active_group["id"] else ""
        out += ("<a class='group-link%s' href='/groups?id=%d'><strong>%s</strong>"
                "<small>%d membre(s)</small></a>"
                % (active, group["id"], E(group["name"]), group["member_count"]))
    out += ("<form method=post action=/groups/create class=group-tools>"
            "<label for=group-name>Créer un groupe</label>"
            "<input id=group-name name=name minlength=2 maxlength=40 required placeholder='Nom du groupe'>"
            "<button class=go type=submit>Créer</button></form></aside><section class=group-chat>")
    if not active_group:
        out += ("<div class=void><b>Choisis un groupe</b>"
                "Les groupes et le partage de photos sont gratuits pendant la bêta.</div>")
    else:
        members = group_members_for(active_group["id"])
        member_names = ", ".join(member.get("display_name") or member["username"]
                                 for member in members)
        out += ("<h2>" + E(active_group["name"]) + "</h2>"
                "<p class=group-members>" + E(member_names) + "</p>")
        if active_group["owner_user_id"] == user["id"]:
            out += ("<form method=post action=/groups/add-member class=group-tools>"
                    "<input type=hidden name=group_id value='%d'>"
                    "<label for=member-name>Ajouter un compte par identifiant</label>"
                    "<div class=r><input id=member-name name=username required maxlength=30 "
                    "placeholder='Identifiant'><button class=sm type=submit>Ajouter</button></div></form>"
                    % active_group["id"])
        discord_url = discord_invite_url()
        if discord_url:
            out += ("<p><a class='btn sm' href='" + E(discord_url)
                    + "' target=_blank rel='noopener noreferrer'>Rejoindre le vocal Discord</a></p>")
        else:
            out += "<p class=account-note>Lien vocal Discord à ajouter prochainement.</p>"
        out += ("<div id=group-log class=chat-log data-group='%d' aria-live=polite>"
                "<div class=void>Chargement des messages…</div></div>"
                "<div id=group-error class=status-line role=status aria-live=polite></div>"
                "<form id=group-send class=chat-send><textarea id=group-body maxlength=2000 "
                "placeholder='Écris un message…'></textarea>"
                "<label class=btn sm for=group-image>Photo</label>"
                "<input id=group-image type=file accept='image/jpeg,image/png,image/webp' "
                "style='display:none'><button class=go type=submit>Envoyer</button></form>"
                "<p class=account-note>Photos JPG, PNG ou WebP · 1 Mo maximum. Bêta gratuite.</p>"
                % active_group["id"])
        out += ("<script>(function(){var log=document.getElementById('group-log');"
                "var group=log.dataset.group;var last=0;var error=document.getElementById('group-error');"
                "function render(items){items.forEach(function(m){if(m.id<=last)return;"
                "var row=document.createElement('div');row.className='chat-row'+(m.mine?' mine':'');"
                "var bubble=document.createElement('div');bubble.className='chat-bubble';"
                "var sender=document.createElement('b');sender.textContent=m.mine?'Vous':m.sender;"
                "var body=document.createElement('p');body.textContent=m.body;"
                "var when=document.createElement('time');when.textContent=m.time;"
                "bubble.appendChild(sender);if(m.body)bubble.appendChild(body);"
                "if(m.image){var image=document.createElement('img');image.className='chat-image';"
                "image.alt='Photo partagée';image.loading='lazy';image.src=m.image_url;"
                "bubble.appendChild(image);}bubble.appendChild(when);row.appendChild(bubble);"
                "log.appendChild(row);last=m.id;});"
                "if(last&&log.querySelector('.void'))log.querySelector('.void').remove();"
                "if(!last&&log.querySelector('.void'))log.querySelector('.void').textContent='Aucun message pour le moment.';"
                "log.scrollTop=log.scrollHeight;}"
                "function refresh(){fetch('/api/groups/messages?group='+encodeURIComponent(group)+'&after='+last,"
                "{cache:'no-store'}).then(function(r){return r.json().then(function(data){"
                "if(!r.ok)throw new Error(data.error||'Messages indisponibles.');return data;});})"
                ".then(function(data){render(data.messages||[]);error.textContent='';})"
                ".catch(function(e){error.textContent=e.message;});}"
                "function send(imageType,imageData){var form=document.getElementById('group-send');"
                "var button=form.querySelector('button');var body=document.getElementById('group-body');"
                "button.disabled=true;fetch('/api/groups/send',{method:'POST',headers:{"
                "'Content-Type':'application/json'},body:JSON.stringify({group_id:Number(group),"
                "body:body.value,image_type:imageType,image_data:imageData})})"
                ".then(function(r){return r.json().then(function(data){if(!r.ok)"
                "throw new Error(data.error||'Envoi impossible.');return data;});})"
                ".then(function(){body.value='';document.getElementById('group-image').value='';"
                "error.textContent='';refresh();}).catch(function(e){error.textContent=e.message;})"
                ".finally(function(){button.disabled=false;});}"
                "document.getElementById('group-send').addEventListener('submit',function(e){"
                "e.preventDefault();var file=document.getElementById('group-image').files[0];"
                "if(!file){send('','');return;}if(file.size>1048576){error.textContent='Photo trop lourde (1 Mo max.).';return;}"
                "var reader=new FileReader();reader.onload=function(){var parts=reader.result.split(',');"
                "send(file.type,parts[1]||'');};reader.onerror=function(){error.textContent='Lecture de la photo impossible.';};"
                "reader.readAsDataURL(file);});refresh();setInterval(refresh,2500);})();</script>")
    out += "</section></div></main>" + foot()
    return out


def page_inbox(acc, q="", mailboxes=None, user=None, session=None, notice=""):
    mailboxes = mailboxes or [acc]
    user = user or {"username": "Invité", "theme": "light"}
    session = session or {}
    items = inbox_messages_for(acc["id"], q)
    index = next((i for i, box in enumerate(mailboxes) if box["id"] == acc["id"]), 0) + 1
    unread = sum(1 for message in items if not message["seen"])
    out = head(acc["address"], theme=user.get("theme") or "light", user=user)
    out += ("<main><div class=card><div class=card-top><span class=tag><i></i>boîte active</span>"
            "<span class=provider>espace privé</span></div>"
            "<p class=inbox-intro>Adresse " + str(index) + " sur " + str(len(mailboxes))
            + " · vos messages se synchronisent automatiquement.</p>"
            "<input class=addr readonly value='" + E(acc["address"]) + "' onclick='this.select()'>"
            "<div class=acts>"
            "<button class=sm type=button aria-live=polite onclick='copyAddress(this)'>"
            "Copier l'adresse</button>")
    out += "<button id=refresh-inbox class=sm type=button>Actualiser</button></div></div>"
    out += ("<form class=mail-switch method=post action=/switch>"
            "<label for=mailbox>Sélecteur de boîte<span class=mailbox-count>"
            + str(len(mailboxes)) + " adresse(s)</span></label>"
            "<select id=mailbox name=account_id onchange='this.form.submit()'>")
    for i, box in enumerate(mailboxes, 1):
        selected = " selected" if box["id"] == acc["id"] else ""
        out += "<option value='%d'%s>Adresse %d · %s</option>" % (
            box["id"], selected, i, E(box["address"]))
    out += "</select><noscript><button class=sm>Changer de boîte</button></noscript></form>"
    limit = PREMIUM_MAILBOX_LIMIT if user.get("is_premium") else FREE_MAILBOX_LIMIT
    if len(mailboxes) < limit:
        out += ("<form method=post action=/add-mailbox class=mail-switch>"
                "<button class=sm type=submit>Créer une adresse supplémentaire</button></form>")
    else:
        out += ("<p class=mail-notice>Limite atteinte : %d adresse(s) pour votre formule.</p>"
                % limit)
    if acc.get("last_error") or user.get("last_error"):
        out += "<details class=sync-diagnostic><summary>Diagnostic de synchronisation</summary>"
        if acc.get("last_error"):
            out += "<p>" + E(acc["last_error"]) + "</p>"
        if user.get("last_error"):
            out += "<p>" + E(user["last_error"]) + "</p>"
        out += "</details>"
    out += ("<div class=bar><span>Réception</span><b><span id=inbox-count>"
            + str(len(items)) + "</span> · <span id=inbox-unread>" + str(unread)
            + "</span> non lu(s)</b></div>"
            "<form id=inbox-search class=search method=get action=/inbox>"
            "<input name=q value='" + E(q) + "' placeholder='Filtrer par expéditeur ou objet...'></form>")
    out += "<div id=inbox-status class=status-line role=status aria-live=polite></div>"
    out += "<div class=list id=inbox-list>"
    if not items:
        out += ("<div class=void><svg viewBox='0 0 24 24' fill=none stroke=currentColor "
                "stroke-width=1.5><rect x=2.5 y=5 width=19 height=14 rx='2'/><path d='M3 7l9 6 9-6'/>"
                "</svg><b>Aucun message pour le moment</b>Les nouveaux messages apparaîtront ici.</div>")
    else:
        for i, m in enumerate(items):
            out += ("<a class='it%s' href='/m/%d' style='animation-delay:%dms'>"
                    "<div class=f><i></i>%s</div><div class=s>%s</div><div class=t>%s</div></a>"
                    % (" read" if m["seen"] else "", m["id"], min(i * 25, 250),
                       E(m["sender"] or "(inconnu)"), E(m["subject"] or "(sans objet)"), E(m["date"])))
    out += "</div></main>"
    out += ("<script>(function(){var list=document.getElementById('inbox-list');"
            "var form=document.getElementById('inbox-search');var status=document.getElementById('inbox-status');"
            "var count=document.getElementById('inbox-count');var unread=document.getElementById('inbox-unread');"
            "function render(data){list.replaceChildren();data.messages.forEach(function(m){"
            "var link=document.createElement('a');link.className='it'+(m.seen?' read':'');link.href='/m/'+m.id;"
            "var from=document.createElement('div');from.className='f';from.textContent=m.sender||'(inconnu)';"
            "var subject=document.createElement('div');subject.className='s';subject.textContent=m.subject||'(sans objet)';"
            "var date=document.createElement('div');date.className='t';date.textContent=m.date||'';"
            "link.appendChild(from);link.appendChild(subject);link.appendChild(date);list.appendChild(link);});"
            "if(!data.messages.length){var empty=document.createElement('div');empty.className='void';"
            "empty.textContent='Aucun message pour le moment.';list.appendChild(empty);}"
            "count.textContent=data.count;unread.textContent=data.unread;status.textContent='';}"
            "function refresh(){var query=form.elements.q.value;fetch('/api/inbox?q='+encodeURIComponent(query),"
            "{cache:'no-store'}).then(function(r){if(!r.ok)throw new Error('Actualisation indisponible.');"
            "return r.json();}).then(render).catch(function(e){status.textContent=e.message;});}"
            "form.addEventListener('submit',function(e){e.preventDefault();"
            "history.replaceState(null,'','/inbox?q='+encodeURIComponent(form.elements.q.value));refresh();});"
            "document.getElementById('refresh-inbox').addEventListener('click',refresh);"
            "setInterval(function(){if(!document.hidden)refresh();},5000);})();</script>" + foot())
    return out


def page_msg(m, user):
    out = head(m["subject"] or "message", theme=user.get("theme") or "light", user=user)
    out += "<main><div class=msg><div class=acts style='justify-content:flex-start;margin-bottom:14px'>"
    out += "<a class='btn sm' href='/inbox'>Retour</a>"
    out += ("<form method=post action='/del/%d'><button class='sm bad'>Supprimer</button></form></div>"
            % m["id"])
    out += "<h1>" + E(m["subject"] or "(sans objet)") + "</h1>"
    out += ("<div class=meta><b>DE </b>" + E(m["sender"]) + " &lt;" + E(m["addr"]) + "&gt;<br>"
            "<b>RECU </b>" + E(m["date"]) + "</div>")
    for i, a in enumerate(json.loads(m["atts"] or "[]")):
        out += ("<div class=att><span>%s - %d Ko</span><a class='btn sm' href='/a/%d/%d'>Ouvrir</a></div>"
                % (E(a.get("filename") or "fichier"), (a.get("size") or 0) // 1024, m["id"], i))
    if m["html"]:
        out += "<iframe sandbox='allow-popups allow-popups-to-escape-sandbox' srcdoc='" + \
               E(m["html"]) + "'></iframe>"
    else:
        out += "<pre>" + E(m["body"] or "(vide)") + "</pre>"
    return out + "</div></main>" + foot()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def version_string(self):
        return "TempMail"

    def out(self, code, body, ct="text/html", extra=None):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        if ct.startswith("text/") or ct == "application/json":
            ct += "; charset=utf-8"
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        for k, v in (extra or {}).items():
            for value in (v if isinstance(v, (list, tuple)) else (v,)):
                self.send_header(k, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def form(self, max_size=16384):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        if n > max_size:
            raise Fail("formulaire trop volumineux")
        raw = self.rfile.read(n).decode("utf-8", "replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def json_payload(self, max_size=1500000):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > max_size:
            raise Fail("requête JSON vide ou trop volumineuse.", 413)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise Fail("Données JSON invalides.", 400) from error
        if not isinstance(payload, dict):
            raise Fail("Un objet JSON est attendu.", 400)
        return payload

    def wants_json(self):
        return "application/json" in self.headers.get("Accept", "")

    def auth_context(self):
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None, None, None
        morsel = jar.get("tempmail_session")
        token = morsel.value if morsel else None
        session = session_info(token)
        user = user_by_id(session["user_id"]) if session else None
        return token, session, user

    def session_cookie(self, token, lifetime):
        jar = SimpleCookie()
        jar["tempmail_session"] = token
        jar["tempmail_session"]["path"] = "/"
        jar["tempmail_session"]["httponly"] = True
        jar["tempmail_session"]["samesite"] = "Strict"
        jar["tempmail_session"]["max-age"] = lifetime
        secure_default = "1" if (PORT_FROM_ENV or HOST == "0.0.0.0") else "0"
        if os.environ.get("TEMPMAIL_COOKIE_SECURE", secure_default).lower() in (
                "1", "true", "yes", "on"):
            jar["tempmail_session"]["secure"] = True
        return jar.output(header="").strip()

    def start_session(self, user, boxes):
        active_id = boxes[0]["id"] if boxes else None
        token, lifetime = create_session(user["id"], active_id, user["mode"])
        if self.wants_json():
            return self.out(200, json.dumps({"ok": True}), "application/json", {
                "Set-Cookie": self.session_cookie(token, lifetime),
            })
        self.out(303, "", extra={
            "Location": "/inbox",
            "Set-Cookie": self.session_cookie(token, lifetime),
        })

    def avatar_upload(self, user):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 1500000:
            return self.out(413, json.dumps({"error": "Image trop lourde (1 Mo maximum)."}),
                            "application/json")
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("objet JSON attendu")
            mime = payload.get("type")
            raw = base64.b64decode(payload.get("data") or "", validate=True)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            return self.out(400, json.dumps({"error": "Image invalide."}), "application/json")
        if len(raw) > 1048576:
            return self.out(413, json.dumps({"error": "Image trop lourde (1 Mo maximum)."}),
                            "application/json")
        if not valid_image_data(mime, raw):
            return self.out(415, json.dumps({"error": "Format d’image non pris en charge."}),
                            "application/json")
        with LOCK:
            CONN.execute("UPDATE users SET avatar=?,avatar_type=? WHERE id=?",
                         (raw, mime, user["id"]))
            CONN.commit()
        self.out(200, json.dumps({"ok": True}), "application/json")

    def do_GET(self):
        """Garde toutes les erreurs côté serveur au lieu de couper la connexion."""
        try:
            return self._do_GET()
        except Fail as error:
            return self.out(error.status or 400, json.dumps(
                {"error": str(error)}), "application/json")
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            return self.out(500, json.dumps(
                {"error": "Erreur interne du serveur TempMail."}), "application/json")

    def _do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p, q = u.path, urllib.parse.parse_qs(u.query)
        _, session, user = self.auth_context()
        if p == "/ping":
            return self.out(200, "ok", "text/plain")
        index_file = resource_path("index.html")
        if p == "/" and os.path.isfile(index_file):
            with open(index_file, "rb") as app_file:
                return self.out(200, app_file.read(), "text/html")
        if p == "/api/me":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            active, boxes = active_mailbox(session)
            return self.out(200, json.dumps({
                "user": {
                    "id": user["id"],
                    "username": user["username"],
                    "display_name": user.get("display_name") or user["username"],
                    "bio": user.get("bio") or "",
                    "status_text": user.get("status_text") or "",
                    "accent": user.get("accent") or "violet",
                    "theme": user.get("theme") or "light",
                    "avatar": bool(user.get("avatar_type")),
                    "premium": bool(user.get("is_premium")),
                    "admin": bool(user.get("is_admin")),
                    "mode": user.get("mode"),
                },
                "mailboxes": [{"id": box["id"], "address": box["address"]}
                              for box in boxes],
                "active_mailbox_id": active["id"] if active else None,
                "mailbox_limit": (PREMIUM_MAILBOX_LIMIT if user.get("is_premium")
                                  else FREE_MAILBOX_LIMIT),
                "groups": groups_for_user(user["id"]),
                "discord_url": discord_invite_url(),
                "ice_servers": ICE_SERVERS,
            }), "application/json")
        if p == "/api/groups":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            return self.out(200, json.dumps({"groups": groups_for_user(user["id"])}),
                            "application/json")
        if p == "/api/admin/users":
            if not session or not user or not user.get("is_admin"):
                return self.out(403, json.dumps(
                    {"error": "Accès réservé à l'administration."}), "application/json")
            return self.out(200, json.dumps({"users": admin_users()}), "application/json")
        if p == "/api/sent":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            with LOCK:
                rows = CONN.execute(
                    "SELECT id,from_addr,reply_to,to_addr,subject,body,created "
                    "FROM sent_messages WHERE user_id=? ORDER BY id DESC LIMIT 100",
                    (user["id"],)
                ).fetchall()
            return self.out(200, json.dumps({"messages": [dict(row) for row in rows]}),
                            "application/json")
        if p == "/api/inbox":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            acc, _ = active_mailbox(session)
            if not acc:
                return self.out(404, json.dumps({"error": "Aucune boîte active."}),
                                "application/json")
            items = inbox_messages_for(acc["id"], (q.get("q") or [""])[0])
            return self.out(200, json.dumps({
                "messages": items,
                "count": len(items),
                "unread": sum(1 for message in items if not message["seen"]),
            }), "application/json")
        if p == "/api/message":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            try:
                message_id = int((q.get("id") or [""])[0])
            except ValueError:
                return self.out(400, json.dumps({"error": "Message invalide."}),
                                "application/json")
            acc, _ = active_mailbox(session)
            if not acc:
                return self.out(404, json.dumps({"error": "Aucune boîte active."}),
                                "application/json")
            with LOCK:
                row = CONN.execute(
                    "SELECT id,sender,addr,subject,body,date,atts,seen FROM messages "
                    "WHERE id=? AND account_id=?",
                    (message_id, acc["id"])
                ).fetchone()
                if row and not row["seen"]:
                    CONN.execute("UPDATE messages SET seen=1 WHERE id=? AND account_id=?",
                                 (message_id, acc["id"]))
                    CONN.commit()
            if not row:
                return self.out(404, json.dumps({"error": "Message introuvable."}),
                                "application/json")
            message = dict(row)
            try:
                attachments = json.loads(message.pop("atts") or "[]")
            except (TypeError, json.JSONDecodeError):
                attachments = []
            message["attachments"] = [{
                "filename": item.get("filename") or "fichier",
                "size": item.get("size") or 0,
                "url": "/a/%d/%d" % (message_id, index),
            } for index, item in enumerate(attachments)]
            message["seen"] = 1
            return self.out(200, json.dumps({"message": message}), "application/json")
        if p == "/api/groups/image":
            if not session or not user:
                return self.out(401, "Connexion requise.", "text/plain")
            try:
                message_id = int((q.get("id") or [""])[0])
            except ValueError:
                return self.out(404, "Photo introuvable.", "text/plain")
            with LOCK:
                image_row = CONN.execute(
                    "SELECT group_id,image,image_type FROM group_messages WHERE id=?",
                    (message_id,)
                ).fetchone()
            if (not image_row or not image_row["image"]
                    or not group_for_user(image_row["group_id"], user["id"])):
                return self.out(404, "Photo introuvable.", "text/plain")
            return self.out(200, image_row["image"], image_row["image_type"])
        if p == "/api/groups/messages":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            try:
                group_id = int((q.get("group") or [""])[0])
                after = max(0, int((q.get("after") or ["0"])[0]))
            except ValueError:
                return self.out(400, json.dumps({"error": "Groupe ou curseur invalide."}),
                                "application/json")
            if not group_for_user(group_id, user["id"]):
                return self.out(404, json.dumps({"error": "Groupe introuvable."}),
                                "application/json")
            return self.out(200, json.dumps({
                "messages": group_messages_for(group_id, user["id"], after)
            }), "application/json")
        if p == "/api/chat/messages":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            address = (q.get("with") or [""])[0].strip()
            peer = chat_peer_by_email(user["id"], address)
            if not peer:
                return self.out(404, json.dumps({"error": "Compte TempMail introuvable."}),
                                "application/json")
            try:
                after = max(0, int((q.get("after") or ["0"])[0]))
            except ValueError:
                return self.out(400, json.dumps({"error": "Curseur invalide."}),
                                "application/json")
            return self.out(200, json.dumps({
                "messages": chat_messages_for(user["id"], peer["id"], after)
            }), "application/json")
        if p == "/api/chat/peers":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            return self.out(200, json.dumps({
                "peers": recent_chat_peers(user["id"])
            }), "application/json")
        if p == "/api/chat/audio":
            if not session or not user:
                return self.out(401, "Connexion requise.", "text/plain")
            try:
                message_id = int((q.get("id") or [""])[0])
            except ValueError:
                return self.out(404, "Vocal introuvable.", "text/plain")
            with LOCK:
                audio = CONN.execute(
                    "SELECT audio,audio_type FROM chat_messages WHERE id=? "
                    "AND (sender_user_id=? OR recipient_user_id=?)",
                    (message_id, user["id"], user["id"])
                ).fetchone()
            if not audio or not audio["audio"] or not audio["audio_type"]:
                return self.out(404, "Vocal introuvable.", "text/plain")
            return self.out(200, audio["audio"], audio["audio_type"])
        if p == "/api/chat/media":
            if not session or not user:
                return self.out(401, "Connexion requise.", "text/plain")
            try:
                message_id = int((q.get("id") or [""])[0])
            except ValueError:
                return self.out(404, "GIF introuvable.", "text/plain")
            with LOCK:
                media = CONN.execute(
                    "SELECT media,media_type FROM chat_messages WHERE id=? "
                    "AND (sender_user_id=? OR recipient_user_id=?)",
                    (message_id, user["id"], user["id"])
                ).fetchone()
            if not media or not media["media"] or media["media_type"] != "image/gif":
                return self.out(404, "GIF introuvable.", "text/plain")
            return self.out(200, media["media"], "image/gif", {
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            })
        if p == "/api/calls/poll":
            if not session or not user:
                return self.out(401, json.dumps({"error": "Connexion requise."}),
                                "application/json")
            try:
                after = max(0, int((q.get("after") or ["0"])[0]))
            except ValueError:
                return self.out(400, json.dumps({"error": "Curseur invalide."}),
                                "application/json")
            signals, incoming = voice_call_events(user["id"], after)
            return self.out(200, json.dumps({
                "signals": signals, "incoming": incoming,
                "ice_servers": ICE_SERVERS,
            }), "application/json")
        if p == "/":
            if session:
                return self.redir("/inbox")
            mode = (q.get("mode") or ["login"])[0]
            return self.out(200, page_auth(view=mode, has_legacy=bool(legacy_user())))
        if p == "/avatar":
            if not user:
                return self.out(404, "absent", "text/plain")
            with LOCK:
                row = CONN.execute("SELECT avatar,avatar_type FROM users WHERE id=?",
                                   (user["id"],)).fetchone()
            if not row or not row["avatar"] or not row["avatar_type"]:
                return self.out(404, "absent", "text/plain")
            return self.out(200, row["avatar"], row["avatar_type"])
        if p == "/profile":
            if not session or not user:
                return self.redir("/")
            return self.out(200, page_profile(user))
        if p == "/vip":
            if not session or not user:
                return self.redir("/")
            return self.out(200, page_vip(user))
        if p == "/groups":
            if not session or not user:
                return self.redir("/")
            groups = groups_for_user(user["id"])
            selected = None
            group_value = (q.get("id") or [""])[0]
            error = ""
            if group_value:
                try:
                    selected = group_for_user(int(group_value), user["id"])
                except ValueError:
                    error = "Groupe invalide."
                if not selected and not error:
                    error = "Groupe introuvable."
            elif groups:
                selected = group_for_user(groups[0]["id"], user["id"])
            return self.out(200, page_groups(user, groups, selected, error))
        if p == "/admin":
            if not session or not user:
                return self.redir("/")
            if not user.get("is_admin"):
                return self.out(403, page_auth("Accès réservé à l'administration."))
            notice = "Compte créé." if (q.get("created") or [""])[0] == "1" else ""
            notice = ("Formule mise à jour." if (q.get("premium") or [""])[0] == "1"
                      else notice)
            return self.out(200, page_admin(user, admin_users(), notice=notice))
        if p == "/compose":
            if not session or not user:
                return self.redir("/")
            return self.out(200, page_compose(user, mailboxes_for_user(user["id"])))
        if p == "/sent":
            if not session or not user:
                return self.redir("/")
            with LOCK:
                rows = CONN.execute(
                    "SELECT * FROM sent_messages WHERE user_id=? ORDER BY id DESC LIMIT 100",
                    (user["id"],)
                ).fetchall()
            notice = "Message envoyé." if (q.get("sent") or [""])[0] == "1" else ""
            return self.out(200, page_sent(user, [dict(row) for row in rows], notice))
        if p == "/chat":
            if not session or not user:
                return self.redir("/")
            address = (q.get("with") or [""])[0].strip()
            peer = chat_peer_by_email(user["id"], address) if address else None
            error = ("Aucun compte TempMail ne possède cette adresse."
                     if address and not peer else "")
            return self.out(200, page_chat(user, peer, recent_chat_peers(user["id"]), error))
        if p == "/inbox":
            if not session or not user:
                return self.redir("/")
            acc, boxes = active_mailbox(session)
            if not acc:
                return self.out(200, page_mailbox_setup(user))
            return self.out(200, page_inbox(acc, (q.get("q") or [""])[0], boxes, user, session))
        if p.startswith("/m/"):
            if not session or not user:
                return self.redir("/")
            acc, _ = active_mailbox(session)
            return self.msg(p[3:], acc, user) if acc else self.redir("/")
        if p.startswith("/a/"):
            if not session or not user:
                return self.out(404, "absent", "text/plain")
            acc, _ = active_mailbox(session)
            a = p.split("/")
            if len(a) > 3 and acc:
                return self.att(a[2], a[3], acc)
        return self.out(404, "<h1>404</h1>")

    def do_POST(self):
        """Garde toutes les erreurs côté serveur au lieu de couper la connexion."""
        try:
            return self._do_POST()
        except Fail as error:
            return self.out(error.status or 400, json.dumps(
                {"error": str(error)}), "application/json")
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            return self.out(500, json.dumps(
                {"error": "Erreur interne du serveur TempMail."}), "application/json")

    def _do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        token, session, user = self.auth_context()
        if p == "/login":
            f = self.form()
            account_user = login_user(f.get("username"), f.get("password"))
            if not account_user:
                if self.wants_json():
                    return self.out(401, json.dumps(
                        {"error": "Identifiant ou mot de passe incorrect."}),
                        "application/json")
                return self.out(200, page_auth("Identifiant ou mot de passe incorrect."))
            boxes = mailboxes_for_user(account_user["id"])
            return self.start_session(account_user, boxes)
        if p == "/register":
            f = self.form()
            try:
                account_user = create_identity(f.get("username"), f.get("password"), guest=False)
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                return self.out(200, page_auth(str(e), view="register"))
            try:
                boxes = provision_mailboxes(account_user)
            except Fail as e:
                account_user = set_user_error(account_user["id"], str(e))
                boxes = mailboxes_for_user(account_user["id"])
            return self.start_session(account_user, boxes)
        if p == "/guest":
            try:
                guest_user = create_identity("", guest=True)
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                return self.out(200, page_auth(str(e)))
            try:
                boxes = provision_mailboxes(guest_user)
            except Fail as e:
                guest_user = set_user_error(guest_user["id"], str(e))
                boxes = mailboxes_for_user(guest_user["id"])
            return self.start_session(guest_user, boxes)
        if p == "/continue":
            guest_user = legacy_user()
            boxes = mailboxes_for_user(guest_user["id"]) if guest_user else []
            if not guest_user or not boxes:
                return self.out(200, page_auth("Aucune ancienne boîte à reprendre."))
            return self.start_session(guest_user, boxes)
        if p == "/logout":
            if session:
                if user and user["mode"] == "guest":
                    boxes = mailboxes_for_user(user["id"])
                    for box in boxes:
                        PROVIDERS.get(box["provider"], Base()).drop(box)
                    with LOCK:
                        CONN.execute(
                            "DELETE FROM messages WHERE account_id IN "
                            "(SELECT id FROM accounts WHERE user_id=?)", (user["id"],))
                        CONN.execute(
                            "DELETE FROM chat_reactions WHERE message_id IN "
                            "(SELECT id FROM chat_messages WHERE sender_user_id=? "
                            "OR recipient_user_id=?)", (user["id"], user["id"]))
                        CONN.execute("DELETE FROM chat_messages WHERE sender_user_id=? "
                                     "OR recipient_user_id=?", (user["id"], user["id"]))
                        CONN.execute(
                            "DELETE FROM group_messages WHERE group_id IN "
                            "(SELECT id FROM chat_groups WHERE owner_user_id=?)", (user["id"],))
                        CONN.execute(
                            "DELETE FROM group_members WHERE group_id IN "
                            "(SELECT id FROM chat_groups WHERE owner_user_id=?)", (user["id"],))
                        CONN.execute("DELETE FROM chat_groups WHERE owner_user_id=?",
                                     (user["id"],))
                        CONN.execute("DELETE FROM group_members WHERE user_id=?", (user["id"],))
                        CONN.execute("DELETE FROM sent_messages WHERE user_id=?", (user["id"],))
                        CONN.execute("DELETE FROM accounts WHERE user_id=?", (user["id"],))
                        CONN.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
                        CONN.execute("DELETE FROM users WHERE id=?", (user["id"],))
                        CONN.commit()
                else:
                    with LOCK:
                        CONN.execute("DELETE FROM sessions WHERE token_hash=?",
                                     (session["token_hash"],))
                        CONN.commit()
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json", {
                    "Set-Cookie": "tempmail_session=; Path=/; Max-Age=0; "
                                  "HttpOnly; SameSite=Strict",
                })
            return self.out(303, "", extra={
                "Location": "/",
                "Set-Cookie": "tempmail_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict",
            })
        if p == "/create" or p == "/local":
            return self.out(410, page_auth("Cette ancienne route est désactivée."))
        if p in ("/api/chat/send", "/api/chat/voice", "/api/chat/gif",
                 "/api/chat/react", "/api/calls/start", "/api/calls/signal",
                 "/api/groups/send") and (not session or not user):
            return self.out(401, json.dumps({"error": "Connexion requise."}),
                            "application/json")
        if not session or not user:
            return self.redir("/")
        if p in ("/admin/users/create", "/admin/users/premium") and not user.get("is_admin"):
            return self.out(403, "Accès réservé à l'administration.", "text/plain")
        if p == "/admin/users/create":
            values = self.form()
            try:
                created_user = create_identity(
                    values.get("username"), values.get("password"), guest=False)
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                return self.out(400, page_admin(user, admin_users(), error=str(e)))
            if self.wants_json():
                return self.out(201, json.dumps({"id": created_user["id"]}), "application/json")
            return self.redir("/admin?created=1")
        if p == "/admin/users/premium":
            values = self.form()
            try:
                user_id = int(values.get("user_id") or "")
            except ValueError:
                if self.wants_json():
                    return self.out(400, json.dumps({"error": "Compte invalide."}),
                                    "application/json")
                return self.out(400, page_admin(
                    user, admin_users(), error="Compte invalide."))
            enabled = values.get("enabled")
            if enabled not in ("0", "1"):
                if self.wants_json():
                    return self.out(400, json.dumps({"error": "État Premium invalide."}),
                                    "application/json")
                return self.out(400, page_admin(
                    user, admin_users(), error="État Premium invalide."))
            with LOCK:
                result = CONN.execute(
                    "UPDATE users SET is_premium=? WHERE id=? AND mode='account' AND is_admin=0",
                    (int(enabled), user_id))
                CONN.commit()
            if result.rowcount != 1:
                if self.wants_json():
                    return self.out(404, json.dumps(
                        {"error": "Compte introuvable ou non modifiable."}), "application/json")
                return self.out(404, page_admin(
                    user, admin_users(), error="Compte introuvable ou non modifiable."))
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json")
            return self.redir("/admin?premium=1")
        if p == "/profile":
            values = self.form()
            display_name = (values.get("display_name") or "").strip()
            bio = (values.get("bio") or "").strip()
            status_text = (values.get("status_text") or "").strip()
            accent = (values.get("accent") or "violet").strip()
            error = ""
            if not display_name or len(display_name) > 40:
                error = "Le nom affiché doit contenir de 1 à 40 caractères."
            elif len(bio) > 240:
                error = "La bio ne peut pas dépasser 240 caractères."
            elif user.get("is_premium") and len(status_text) > 80:
                error = "Le statut ne peut pas dépasser 80 caractères."
            elif user.get("is_premium") and accent not in (
                    "violet", "blue", "rose", "emerald", "amber"):
                error = "Cette couleur de profil n’est pas disponible."
            if error:
                if self.wants_json():
                    return self.out(400, json.dumps({"error": error}), "application/json")
                return self.out(400, page_profile(user, error))
            with LOCK:
                if user.get("is_premium"):
                    CONN.execute(
                        "UPDATE users SET display_name=?,bio=?,status_text=?,accent=? WHERE id=?",
                        (display_name, bio, status_text, accent, user["id"]))
                else:
                    CONN.execute(
                        "UPDATE users SET display_name=?,bio=? WHERE id=?",
                        (display_name, bio, user["id"]))
                CONN.commit()
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json")
            return self.redir("/profile")
        if p == "/groups/create":
            values = self.form()
            try:
                group_id = create_group(
                    user, values.get("name"), values.get("vip_only") == "1")
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                return self.out(400, page_groups(user, groups_for_user(user["id"]),
                                                 error=str(e)))
            if self.wants_json():
                return self.out(201, json.dumps({"id": group_id}), "application/json")
            return self.redir("/groups?id=%d" % group_id)
        if p == "/groups/add-member":
            values = self.form()
            try:
                group_id = int(values.get("group_id") or "")
                add_group_member(group_id, user["id"], values.get("username"))
            except ValueError:
                if self.wants_json():
                    return self.out(400, json.dumps({"error": "Groupe invalide."}),
                                    "application/json")
                return self.out(400, page_groups(
                    user, groups_for_user(user["id"]), error="Groupe invalide."))
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                try:
                    selected = group_for_user(int(values.get("group_id") or ""), user["id"])
                except ValueError:
                    selected = None
                return self.out(400, page_groups(
                    user, groups_for_user(user["id"]), selected, str(e)))
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json")
            return self.redir("/groups?id=%d" % group_id)
        if p == "/api/calls/start":
            try:
                payload = self.json_payload(max_size=16000)
                call_id, peer = create_voice_call(user["id"], payload.get("address"))
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(201, json.dumps({
                "call_id": call_id,
                "peer": {"username": peer["username"],
                         "display_name": peer["display_name"],
                         "address": peer["address"]},
            }), "application/json")
        if p == "/api/calls/signal":
            try:
                payload = self.json_payload(max_size=160000)
                call_id = payload.get("call_id")
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 100:
                    raise Fail("Identifiant d’appel invalide.")
                send_voice_signal(user["id"], call_id, payload.get("kind"),
                                  payload.get("payload", {}))
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(200, json.dumps({"ok": True}), "application/json")
        if p == "/api/chat/voice":
            try:
                payload = self.json_payload(
                    max_size=(MAX_VOICE_NOTE_BYTES * 4 // 3) + 65536)
                address = payload.get("with")
                if not isinstance(address, str):
                    raise Fail("Adresse TempMail invalide.")
                peer = chat_peer_by_email(user["id"], address.strip())
                if not peer:
                    raise Fail("Compte TempMail introuvable.", 404)
                encoded = payload.get("audio_data")
                if not isinstance(encoded, str):
                    raise Fail("Fichier vocal invalide.")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError, TypeError) as error:
                    raise Fail("Fichier vocal invalide.") from error
                message_id = create_chat_message(
                    user["id"], peer["id"], "", raw, payload.get("audio_type", ""))
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(201, json.dumps({"id": message_id}), "application/json")
        if p == "/api/chat/gif":
            try:
                payload = self.json_payload(
                    max_size=(MAX_CHAT_GIF_BYTES * 4 // 3) + 65536)
                address = payload.get("with")
                if not isinstance(address, str):
                    raise Fail("Adresse TempMail invalide.")
                peer = chat_peer_by_email(user["id"], address.strip())
                if not peer:
                    raise Fail("Compte TempMail introuvable.", 404)
                encoded = payload.get("image_data")
                if not isinstance(encoded, str):
                    raise Fail("GIF invalide.")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError, TypeError) as error:
                    raise Fail("GIF invalide.") from error
                message_id = create_chat_message(
                    user["id"], peer["id"], payload.get("body", ""),
                    media=raw, media_type="image/gif",
                    reply_to_id=payload.get("reply_to_id"))
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(201, json.dumps({"id": message_id}), "application/json")
        if p == "/api/groups/send":
            try:
                payload = self.json_payload(
                    max_size=(MAX_CHAT_GIF_BYTES * 4 // 3) + 65536)
                group_id = int(payload.get("group_id") or "")
                message_id = store_group_message(
                    group_id, user, payload.get("body", ""),
                    payload.get("image_type", ""), payload.get("image_data", ""))
            except (TypeError, ValueError):
                return self.out(400, json.dumps({"error": "Groupe invalide."}),
                                "application/json")
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(201, json.dumps({"id": message_id}), "application/json")
        if p == "/api/chat/send":
            f = self.form(max_size=32000)
            peer = chat_peer_by_email(user["id"], (f.get("with") or "").strip())
            if not peer:
                return self.out(404, json.dumps({"error": "Compte TempMail introuvable."}),
                                "application/json")
            try:
                reply_to_id = f.get("reply_to_id") or None
                if reply_to_id is not None:
                    reply_to_id = int(reply_to_id)
                message_id = create_chat_message(
                    user["id"], peer["id"], f.get("body") or "",
                    reply_to_id=reply_to_id)
            except ValueError:
                return self.out(400, json.dumps({"error": "Message cité invalide."}),
                                "application/json")
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(201, json.dumps({"id": message_id}), "application/json")
        if p == "/api/chat/react":
            values = self.form(max_size=4000)
            try:
                message_id = int(values.get("message_id") or "")
                toggle_chat_reaction(user["id"], message_id, values.get("emoji") or "")
            except ValueError:
                return self.out(400, json.dumps({"error": "Message invalide."}),
                                "application/json")
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            return self.out(200, json.dumps({"ok": True}), "application/json")
        if p == "/send":
            values = self.form(max_size=300000)
            boxes = mailboxes_for_user(user["id"])
            if not boxes:
                return self.out(200, page_mailbox_setup(user))
            to_addr = (values.get("to_addr") or "").strip()
            reply_to = (values.get("reply_to") or "").strip()
            subject = (values.get("subject") or "").strip()
            body = values.get("body") or ""
            try:
                validate_outgoing_email(to_addr, reply_to, subject, body)
                try:
                    config = smtp_config()
                    config_error = None
                except Fail as e:
                    config, config_error = None, str(e)
                with LOCK:
                    reply_box = CONN.execute(
                        "SELECT 1 FROM accounts WHERE user_id=? AND lower(address)=lower(?)",
                        (user["id"], reply_to)
                    ).fetchone()
                    sent_count = CONN.execute(
                        "SELECT COUNT(*) FROM sent_messages WHERE user_id=? AND created>?",
                        (user["id"], time.time() - 3600)
                    ).fetchone()[0]
                if not reply_box:
                    raise Fail("Choisis une de tes propres adresses comme adresse de réponse.")
                if sent_count >= 10:
                    raise Fail("Limite de 10 e-mails par heure atteinte.", 429)
                delivered_internal = deliver_internal_email(
                    user["username"], reply_to, to_addr, subject, body)
                if not delivered_internal:
                    if not config:
                        raise Fail(config_error or
                                   "Cette adresse est externe. Configure un serveur SMTP pour l'envoyer.")
                    send_external_email(to_addr, reply_to, subject, body)
            except Fail as e:
                if self.wants_json():
                    return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                    "application/json")
                return self.out(e.status or 200,
                                page_compose(user, boxes, str(e), values))
            with LOCK:
                CONN.execute(
                    "INSERT INTO sent_messages "
                    "(user_id,from_addr,reply_to,to_addr,subject,body,created) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (user["id"], config["from_address"] if not delivered_internal else reply_to,
                     reply_to, to_addr, subject, body, time.time()))
                CONN.commit()
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True, "message": "Message envoyé."}),
                                "application/json")
            return self.redir("/sent?sent=1")
        if p == "/theme":
            theme = self.form().get("theme")
            if theme not in ("light", "dark"):
                return self.out(400, json.dumps({"error": "Thème invalide."}), "application/json")
            with LOCK:
                CONN.execute("UPDATE users SET theme=? WHERE id=?", (theme, user["id"]))
                CONN.commit()
            return self.out(204, "", "text/plain")
        if p == "/avatar":
            return self.avatar_upload(user)
        if p == "/avatar/delete":
            with LOCK:
                CONN.execute("UPDATE users SET avatar=NULL,avatar_type=NULL WHERE id=?",
                             (user["id"],))
                CONN.commit()
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json")
            return self.redir("/profile")
        if p == "/create-mailboxes":
            try:
                boxes = provision_mailboxes(user)
            except Fail as e:
                user = set_user_error(user["id"], str(e))
                return self.out(200, page_mailbox_setup(user))
            if boxes:
                with LOCK:
                    CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                                 (boxes[0]["id"], session["token_hash"]))
                    CONN.commit()
            return self.redir("/inbox")
        if p == "/switch":
            try:
                account_id = int(self.form().get("account_id") or "")
            except ValueError:
                return self.out(400, "boîte invalide", "text/plain")
            with LOCK:
                exists = CONN.execute(
                    "SELECT 1 FROM accounts WHERE id=? AND user_id=?",
                    (account_id, user["id"])).fetchone()
                if not exists:
                    return self.out(404, "boîte introuvable", "text/plain")
                CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                             (account_id, session["token_hash"]))
                CONN.commit()
            if self.wants_json():
                return self.out(200, json.dumps({"ok": True}), "application/json")
            return self.redir("/inbox")
        if p == "/api/mailboxes":
            acc, boxes = active_mailbox(session)
            if not acc:
                try:
                    # Le bouton dit « créer une adresse » : n'en créer qu'une seule.
                    boxes = provision_mailboxes(user, 1)
                except Fail as e:
                    set_user_error(user["id"], str(e))
                    return self.out(e.status or 503, json.dumps({"error": str(e)}),
                                    "application/json")
                if not boxes:
                    return self.out(503, json.dumps(
                        {"error": "Impossible de créer une adresse pour le moment."}),
                        "application/json")
                box = boxes[0]
                with LOCK:
                    CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                                 (box["id"], session["token_hash"]))
                    CONN.commit()
                return self.out(201, json.dumps({
                    "mailbox": {"id": box["id"], "address": box["address"]},
                    "mailboxes": [{"id": item["id"], "address": item["address"]}
                                  for item in boxes],
                }), "application/json")
            try:
                box = add_mailbox_for_user(user)
            except Fail as e:
                return self.out(e.status or 400, json.dumps({"error": str(e)}),
                                "application/json")
            with LOCK:
                CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                             (box["id"], session["token_hash"]))
                CONN.commit()
            return self.out(201, json.dumps({
                "mailbox": {"id": box["id"], "address": box["address"]},
                "mailboxes": [{"id": item["id"], "address": item["address"]}
                              for item in mailboxes_for_user(user["id"])],
            }), "application/json")
        if p == "/add-mailbox":
            acc, boxes = active_mailbox(session)
            if not acc:
                return self.redir("/")
            limit = PREMIUM_MAILBOX_LIMIT if user.get("is_premium") else FREE_MAILBOX_LIMIT
            if len(boxes) >= limit:
                return self.out(409, page_inbox(acc, "", boxes, user, session,
                                                "Vous avez atteint la limite de %d adresse(s)." % limit))
            try:
                box = add_mailbox_for_user(user)
            except Fail as e:
                user = set_user_error(user["id"], str(e))
                return self.out(200, page_inbox(acc, "", boxes, user, session))
            user = set_user_error(user["id"], None)
            with LOCK:
                CONN.execute("UPDATE sessions SET active_account_id=? WHERE token_hash=?",
                             (box["id"], session["token_hash"]))
                CONN.commit()
            return self.redir("/inbox")
        if p.startswith("/del/"):
            acc, _ = active_mailbox(session)
            if not acc:
                return self.redir("/")
            try:
                message_id = int(p[5:])
            except ValueError:
                return self.out(400, "message invalide", "text/plain")
            with LOCK:
                row = CONN.execute(
                    "SELECT uid FROM messages WHERE id=? AND account_id=?",
                    (message_id, acc["id"])).fetchone()
                if row:
                    CONN.execute("DELETE FROM messages WHERE id=? AND account_id=?",
                                 (message_id, acc["id"]))
                    CONN.commit()
            if row:
                provider = PROVIDERS.get(acc["provider"])
                if provider:
                    try:
                        provider.delete(acc, row["uid"])
                    except Fail as e:
                        with LOCK:
                            CONN.execute("UPDATE accounts SET last_error=? WHERE id=?",
                                         (str(e), acc["id"]))
                            CONN.commit()
            return self.redir("/inbox")
        return self.out(404, "<h1>404</h1>")

    def redir(self, to):
        self.out(303, "", "text/html", {"Location": to})

    def msg(self, mid, acc, user):
        if not acc:
            return self.redir("/")
        try:
            message_id = int(mid)
        except ValueError:
            return self.out(404, "<h1>Message introuvable</h1>")
        with LOCK:
            r = CONN.execute("SELECT * FROM messages WHERE id=? AND account_id=?",
                             (message_id, acc["id"])).fetchone()
            if r:
                CONN.execute("UPDATE messages SET seen=1 WHERE id=? AND account_id=?",
                             (message_id, acc["id"]))
                CONN.commit()
        if not r:
            return self.out(404, "<h1>message introuvable</h1>")
        return self.out(200, page_msg(dict(r), user))

    def att(self, mid, idx, acc):
        if not acc:
            return self.out(404, "absent", "text/plain")
        try:
            message_id = int(mid)
            attachment_index = int(idx)
        except ValueError:
            return self.out(404, "absent", "text/plain")
        with LOCK:
            r = CONN.execute("SELECT atts FROM messages WHERE id=? AND account_id=?",
                             (message_id, acc["id"])).fetchone()
        if not r:
            return self.out(404, "absent", "text/plain")
        try:
            a = json.loads(r["atts"] or "[]")[attachment_index]
        except (ValueError, IndexError, TypeError):
            return self.out(404, "absent", "text/plain")
        if not a.get("url"):
            return self.out(404, "lien indisponible")
        q = urllib.request.Request(a["url"], headers={"User-Agent": UA})
        if acc.get("token"):
            q.add_header("Authorization", "Bearer " + acc["token"])
        try:
            with urllib.request.urlopen(q, timeout=30) as resp:
                blob = resp.read()
        except (urllib.error.URLError, TimeoutError) as e:
            return self.out(502, str(e))
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % (a.get("filename") or "fichier").replace('"', ""))
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        try:
            self.wfile.write(blob)
        except Exception:
            pass


class Srv(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def create_server(host=None, port=None):
    """Crée le serveur HTTP sans le lancer (utilisé par main() et l'app .exe)."""
    return Srv((HOST if host is None else host, PORT if port is None else port), H)


def busy(port):
    s = socket.socket()
    s.settimeout(0.25)
    try:
        probe_host = "127.0.0.1" if HOST == "0.0.0.0" else HOST
        s.connect((probe_host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    global PORT
    requested_port = "--port" in sys.argv or PORT_FROM_ENV
    if "--port" in sys.argv:
        PORT = int(sys.argv[sys.argv.index("--port") + 1])

    print("\n  =========================================")
    print("   TEMPMAIL build %s" % BUILD)
    print("   fichier : %s" % os.path.abspath(__file__))
    print("  =========================================")

    threading.Thread(target=poll, daemon=True).start()
    srv = None
    ports = (PORT,) if requested_port else range(PORT, PORT + 12)
    for p in ports:
        if busy(p):
            print("  port %d occupe -> suivant" % p)
            continue
        try:
            srv = create_server(HOST, p)
            PORT = p
            break
        except OSError as e:
            print("  port %d refuse (%s)" % (p, e))
    if not srv:
        print("  aucun port libre")
        return 1

    print("")
    if HOST == "0.0.0.0":
        print("  >>> ecoute reseau : 0.0.0.0:%d" % PORT)
        url = ""
    else:
        url = "http://%s:%d/" % (HOST, PORT)
        print("  >>> OUVRE CE LIEN :  %s" % url)
    print("  ctrl+c pour arreter\n")
    if ("--no-browser" not in sys.argv and not PORT_FROM_ENV
            and HOST in ("127.0.0.1", "localhost")):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\narret.")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())