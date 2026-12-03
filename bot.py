        print(f"[DISCORD] Impossible d'effacer l'ancien délai : {error}", flush=True)


async def _wait_until_retry_allowed():
    deadline = _load_discord_retry_deadline()
    remaining = deadline - time.time()
    if remaining > 0:
        print(
            f"[DISCORD] Verrou de sécurité actif : aucune tentative pendant encore "
            f"{int(remaining)} s. Flask reste disponible.", flush=True
        )
        await asyncio.sleep(remaining)


async def run_discord_with_backoff(token):
    """Garde Flask disponible, respecte Retry-After et évite les reprises agressives."""
    delay = 60.0
    max_backoff = 900.0
    await _wait_until_retry_allowed()

    while True:
        wait_seconds = delay
        retry_reason = "discord_login_backoff"
        print(
            f"[DISCORD] Tentative de connexion; secours actuel : {int(delay)} s.",
            flush=True,
        )
        try:
            await bot.start(token, reconnect=True)
            print("[DISCORD] bot.start() s'est terminé sans exception.", flush=True)
            wait_seconds = delay
        except asyncio.CancelledError:
            raise
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            retry_after = _retry_after_from_http_exception(error)
            cloudflare_block = _is_cloudflare_block(error)
            if status == 429:
                if retry_after is not None and retry_after > 0:
                    wait_seconds = max(delay, retry_after)
                elif cloudflare_block:
                    wait_seconds = max(delay, CLOUDFLARE_FALLBACK_COOLDOWN)
                else:
                    wait_seconds = max(delay, 300.0)
                category = "Cloudflare / 1015" if cloudflare_block else "HTTP 429"
                retry_reason = "cloudflare_429" if cloudflare_block else "http_429"
                print(
                    f"[DISCORD] {category} à la connexion. Respect du refroidissement : "
                    f"{int(wait_seconds)} s. Détail: {_short_error_message(error)}",
                    flush=True,
                )
            else:
                # Les erreurs 401/403 répétées sont des requêtes invalides. Ne pas
                # marteler l'API toutes les minutes si le secret ou les permissions sont faux.
                wait_seconds = max(delay, 3600.0 if status in (401, 403) else 300.0)
                print(
                    f"[DISCORD] Erreur HTTP de connexion (status={status}). "
                    f"Nouvel essai au plus tôt dans {int(wait_seconds)} s. "
                    f"Détail: {_short_error_message(error)}",
                    flush=True,
                )
        except discord.LoginFailure as error:
            wait_seconds = max(delay, 3600.0)
            print(
                f"[DISCORD] Échec d'authentification. Vérifie DISCORD_TOKEN dans Render. "
                f"Nouvel essai au plus tôt dans {int(wait_seconds)} s. "
                f"Détail: {_short_error_message(error)}",
                flush=True,
            )
        except (OSError, asyncio.TimeoutError) as error:
            wait_seconds = delay
            print(
                f"[DISCORD] Erreur réseau temporaire: {type(error).__name__}: {error}. "
                f"Nouvel essai dans {int(wait_seconds)} s.", flush=True,
            )
        except Exception as error:
            wait_seconds = delay
            print(
                f"[DISCORD] Erreur inattendue: {type(error).__name__}: "
                f"{_short_error_message(error)}. Nouvel essai dans {int(wait_seconds)} s.",
                flush=True,
            )

        deadline = time.time() + wait_seconds
        if wait_seconds >= 300.0:
            _save_discord_retry_deadline(deadline, retry_reason)
        print(
            f"[DISCORD] Flask reste actif. Pas de nouvelle tentative avant "
            f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(deadline))}.",
            flush=True,
        )
        await asyncio.sleep(wait_seconds)
        delay = min(max(delay * 2, 60.0), max_backoff)


async def main():
    print(f"[BUILD] BOT_BUILD_ID={BOT_BUILD_ID}", flush=True)
    print("[STARTUP] main() démarré.", flush=True)
    flask_thread = Thread(target=run_flask, daemon=True, name="flask-server")
    flask_thread.start()
    print(f"[STARTUP] Thread Flask lancé (alive={flask_thread.is_alive()}).", flush=True)

    # Let HTTP health checks succeed before attempting Discord login.
    await asyncio.sleep(1.0)
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    print(f"[STARTUP] Variable DISCORD_TOKEN présente: {'oui' if bool(token) else 'NON' }.", flush=True)
    if not token:
        print(
            "[ERREUR] DISCORD_TOKEN est absente ou vide dans Render > Environment. "
            "L'API web reste active; Discord ne peut pas se connecter.",
            flush=True,
        )
        while True:
            await asyncio.sleep(3600)

    await run_discord_with_backoff(token)


if __name__ == "__main__":
    asyncio.run(main())
