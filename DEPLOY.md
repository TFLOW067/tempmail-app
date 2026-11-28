# TempMail — déploiement gratuit + application Windows

## Ce qu'il faut savoir

`index.html` contient toute l'interface. `tempmail.py` fournit **l'API, les sessions,
la base SQLite, le chat, les appels et la réception des mails**. Les deux doivent être
servis par le **même serveur Python**. Un hébergement purement statique (Netlify,
GitHub Pages, Vercel statique) ne peut donc pas faire fonctionner les comptes.

## 1. Application Windows (.exe)

Le `.exe` est déjà compilé : `dist\TempMail.exe`.

- Interface identique au site, dans une fenêtre native (pywebview / Edge WebView2).
- Serveur Python intégré, base `tempmail.db` créée **à côté du .exe**.
- Pas besoin de Python installé sur l'ordinateur cible.
- À savoir : si le PC n'a pas le runtime WebView2 (Windows 10 ancien), installe
  « Microsoft Edge WebView2 Runtime » (présent sur Windows 11).
- Pour recompiler après modification : `.\build_exe.ps1`.

Pour tester en source sans compilation :

```powershell
python desktop.py
```

## 2. Hébergement Python gratuit (Render)

Le dépôt est prêt : `render.yaml`, `Procfile`, `requirements.txt`.

1. Crée un compte sur https://render.com et connecte ton GitHub.
2. Pousse ce dossier sur un dépôt GitHub (ou utilise « Deploy Blueprint » avec `render.yaml`).
3. Sur Render : **New → Blueprint** → sélectionne le dépôt → **Apply**.
4. Renseigne les variables `sync: false` :
   - `TEMPMAIL_ADMIN_USERNAME` (obligatoire pour la page Administration)
   - `TEMPMAIL_ADMIN_PASSWORD` (8 caractères minimum)
   - SMTP facultatif : `TEMPMAIL_SMTP_HOST`, `TEMPMAIL_SMTP_PORT` (587),
     `TEMPMAIL_SMTP_USERNAME`, `TEMPMAIL_SMTP_PASSWORD`, `TEMPMAIL_SMTP_FROM`
   - `TEMPMAIL_DISCORD_URL` facultatif (https://discord.gg/... ou discord.com).
5. Render fournit automatiquement `PORT` ; `HOST=0.0.0.0` est déjà dans le blueprint.
6. Vérifie `https://TON-SERVICE.onrender.com/ping` → `ok`.

⚠️ Le plan gratuit Render redémarre après inactivité et **ne garde pas de disque persistant** :
la base SQLite est réinitialisée à chaque redéploiement/restart. Pour garder les comptes,
passe à un plan payant avec disque persistant monté en `/data` et mets
`TEMPMAIL_DB_PATH=/data/tempmail.db`.

Alternative gratuite : **Koyeb** (https://koyeb.com) —organisation gratuite,
service Web depuis GitHub :
- Build : `Buildpacks` (détecte Python) ou commande `pip install -r requirements.txt`
- Run : `python tempmail.py --no-browser`
- Variables d'environnement : les mêmes que ci-dessus, avec `HOST=0.0.0.0`.
- Même limitation sur la persistance du fichier SQLite.

## 3. Envoi d'e-mails

- De compte TempMail à compte TempMail : livraison interne immédiate, sans configuration.
- Vers Gmail / Hotmail / Outlook : **relais SMTP obligatoire** (variables ci-dessus).
  L'adresse `TEMPMAIL_SMTP_FROM` doit être vérifiée auprès du fournisseur SMTP.

## 4. Sécurité

- Ne mets **jamais** de mot de passe dans `index.html` ou dans un dépôt public.
- Les mots de passe utilisateurs sont stockés en PBKDF2-SHA256 (310 000 tours) + sel.
- Les cookies de session sont `HttpOnly`, `SameSite=Strict`, et `Secure` en production.
- En production, utilise HTTPS (fourni par Render/Koyeb).

## 5. Fichiers

| Fichier | Rôle |
| --- | --- |
| `index.html` | Interface (identique au site d'origine, bugs corrigés) |
| `tempmail.py` | Serveur HTTP + API + SQLite |
| `desktop.py` | Lanceur de l'application Windows |
| `dist/TempMail.exe` | Application Windows compilée |
| `render.yaml` | Déploiement Render en un clic |
| `Procfile` | Commande de démarrage pour Koyeb/Railway |
| `tempmail.db` | Base locale (copie de départ) |
