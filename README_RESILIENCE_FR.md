# Live-Chat – Pack de résilience v1 (7 décembre 2026)

Ce pack part des fichiers `bot.py` et `core.pyw` partagés dans la conversation le 4 décembre 2026.

## Ce que cette version fait

1. `supervisor.py` lance `bot.py` comme processus enfant et le relance si le processus se termine. Le délai augmente en cas de crashs rapprochés (5 à 120 secondes) pour éviter une boucle de redémarrage agressive.
2. `bot.py` surveille la présence de son thread Flask/Waitress et la tâche de connexion Discord. Si le serveur web s'arrête, le processus se termine et le superviseur le relance.
3. La file courante et les éléments en attente sont sauvegardés dans `bot_queue_state.json`. Au prochain `on_ready`, le bot essaie de retrouver les messages source Discord, rafraîchit les URLs des pièces jointes et recrée les boutons Stop.
4. `/health` renvoie le build et l'état de la connexion Discord.
5. `core.pyw` accepte plusieurs URL API dans `api_base_url.txt`. Si une URL renvoie une erreur réseau, 404 ou 5xx, il essaie la suivante. Quand l'URL principale revient et que `/health` indique `discord_connected: true`, il revient au principal.

## Limites importantes – à lire avant d'ajouter un deuxième serveur

- Le superviseur ne peut pas redémarrer un nœud Altare indisponible, une console blanche ou une panne réseau complète. Il ne fonctionne que tant que l'environnement d'hébergement exécute encore le superviseur.
- `bot_storage.json` et `bot_queue_state.json` sont des fichiers locaux. Ils permettent de récupérer l'état après un crash du processus **si le disque de l'application est conservé**. Ils ne constituent pas une sauvegarde externe garantie en cas de suppression/recréation de l'application ou de perte du disque.
- Le support multi-URL dans `core.pyw` est une préparation technique, pas un basculement multi-hébergeur complet à lui seul.
- **Ne mets pas encore l'URL Render ou d'un autre hôte dans `api_base_url.txt`.** Avant d'activer un second serveur, il faudra que les deux hôtes utilisent le même stockage persistant pour la file et les préférences, et qu'un verrou partagé empêche deux copies du bot Discord de traiter les mêmes messages. Sans ça, tu risques une file différente sur chaque hôte et des doublons Discord.
- La vraie reprise après une panne complète d'Altare sera faite à l'étape suivante, après mise en place et test du stockage partagé + verrou du bot. Ce pack v1 n'annonce donc pas encore un basculement automatique complet entre hébergeurs.

## Installation sur Altare

À la racine du dépôt GitHub (`soramarco/live-chat-bot`, branche `main`), remplacer les fichiers correspondants avec ceux du pack :

- `bot.py`
- `core.pyw`
- `requirements.txt`
- `Procfile`
- ajouter `supervisor.py`
- ajouter `.gitignore`
- garder `api_base_url.txt`, mais vérifier son URL (voir ci-dessous)

Dans Altare → Deployments → Settings :

- Répertoire racine : `./`
- Environnement : Python 3.13
- Commande d'installation : `pip install -r requirements.txt`
- Commande de build : vide
- Commande de démarrage : `python -u supervisor.py`
- Chemin du contrôle de santé : `/health`
- Variable d'environnement : `DISCORD_TOKEN` (à saisir directement dans Altare, jamais dans GitHub)
- Lors d'un push : « Me demander d'abord » est conseillé pendant les essais.

La commande de démarrage Altare doit être `python -u supervisor.py`, pas `flask --app bot run ...` et pas `python -u bot.py` si tu veux activer le superviseur.

## URL API

`api_base_url.txt` est lu depuis la branche `main` de GitHub. Il accepte une URL de base par ligne, sans chemin `/get_next_meme` ou `/pop_meme`.

La ligne présente dans ce pack (`http://88.211.218.115:25017`) est l'ancienne adresse observée dans la console le 3 décembre. **Si la nouvelle application Altare affiche une autre adresse HTTPS ou IP/port, remplace cette ligne par l'adresse exacte affichée sur l'application avant de diffuser le nouveau `core.pyw`. Ne devine pas le domaine ou le port.**

Pour le moment, garde une seule URL dans ce fichier. N'ajoute le secours qu'après la mise en place du stockage partagé et du verrou de bot.

## Données locales

- `bot_storage.json` : préférences et identités des utilisateurs.
- `bot_queue_state.json` : média courant et file d'attente sérialisés.
- Ces fichiers sont créés à l'exécution et sont exclus de Git par `.gitignore`.
- Ne commit jamais `.env`, les tokens, ni les fichiers de stockage utilisateur.

## Réglages de surveillance Altare

Dans les paramètres de l'application :

- Contrôle de santé : `/health`.
- Activer la surveillance de disponibilité et les notifications d'incident si elles sont proposées dans ton espace.
- Faire un snapshot manuel avant toute migration ou grosse modification. Ne choisis pas de sauvegarde automatique payante ou d'option Plus.

## Render Free – compromis

Render indique qu'un service Web Free s'arrête après 15 minutes sans trafic HTTP entrant ni message WebSocket entrant, et se réveille à la prochaine requête avec un délai habituel d'environ une minute. Les WebSocket reçevant régulièrement des messages peuvent donc éviter l'inactivité, mais Render peut redémarrer un service Free à tout moment. Le système de fichiers du service Free est éphémère. Le quota est de 750 heures d'instance par espace de travail et par mois, partagé entre les services Free.

Conséquence : Render peut servir de secours d'essai, mais on ne doit pas compter sur son disque local pour préserver la file, ni garantir une reprise instantanée.

## Validation après déploiement

Dans les journaux, rechercher dans cet ordre :

1. `[SUPERVISOR] bot.py lancé`
2. `[BUILD] BOT_BUILD_ID=2026-12-07-process-recovery-v1`
3. `[FLASK] Démarrage de l'API sur 0.0.0.0:...`
4. `/health` doit renvoyer `status: ok`
5. `[STARTUP] Variable DISCORD_TOKEN présente: oui`
6. `[DISCORD] Connexion réussie`

Un HTTP `/health` à 200 vérifie que l'API HTTP tourne ; le JSON indique séparément `discord_connected`. Une réponse HTTP saine ne prouve pas à elle seule que Discord est connecté.

## Budget

Ce pack n'ajoute aucun service, aucun achat de Bolts et aucune option payante. Reste sur Always Free, n'ajoute pas de carte bancaire et refuse toute proposition Plus/upgrade. Vérifie le panneau de ressources et la facturation avant de créer une ressource supplémentaire.
