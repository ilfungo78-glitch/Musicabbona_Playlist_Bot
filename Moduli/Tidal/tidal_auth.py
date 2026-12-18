
import base64
import hashlib
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
TOKEN_FILE = BASE_DIR / "Dati" / "tokens.json"

AUTH_URL = "https://login.tidal.com/authorize"
TOKEN_URL = "https://auth.tidal.com/v1/oauth2/token"


def base64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def main():
    if not CONFIG_FILE.exists():
        print("ERRORE: config.json non trovato.")
        return

    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    client_id = config.get("client_id", "").strip()
    redirect_uri = config.get(
        "redirect_uri", "http://127.0.0.1:8765/callback"
    ).strip()
    scopes = config.get("scopes", ["playlists.read", "user.read"])

    if not client_id or client_id == "INSERISCI_QUI_IL_TUO_CLIENT_ID":
        print("ERRORE: inserisci il Client ID in config.json.")
        return

    parsed_redirect = urllib.parse.urlparse(redirect_uri)
    if parsed_redirect.scheme != "http" or parsed_redirect.hostname != "127.0.0.1":
        print("ERRORE: il redirect deve usare http://127.0.0.1.")
        return

    port = parsed_redirect.port or 80
    callback_path = parsed_redirect.path or "/"

    verifier = base64url(secrets.token_bytes(32))
    challenge = base64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(32)
    result = {}

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            request_url = urllib.parse.urlparse(self.path)

            if request_url.path != callback_path:
                self.send_error(404)
                return

            params = urllib.parse.parse_qs(request_url.query)
            received_state = params.get("state", [""])[0]

            if not secrets.compare_digest(received_state, state):
                result["error"] = "State OAuth non valido."
                message = "Risposta OAuth non valida. Puoi chiudere questa scheda."
            elif params.get("error"):
                result["error"] = params["error"][0]
                message = "Autorizzazione non completata. Puoi chiudere questa scheda."
            elif not params.get("code"):
                result["error"] = "Codice OAuth assente."
                message = "Codice di autorizzazione assente. Puoi chiudere questa scheda."
            else:
                result["code"] = params["code"][0]
                message = "Risposta ricevuta. Torna al Prompt dei comandi."

            body = (
                "<!doctype html><html><meta charset='utf-8'>"
                "<title>Musicabbona - TIDAL</title><body>"
                "<h2>" + message + "</h2></body></html>"
            ).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

            threading.Thread(target=self.server.shutdown, daemon=True).start()

        def log_message(self, format, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    except OSError as exc:
        print(f"ERRORE: impossibile aprire la porta {port}: {exc}")
        print("Verifica che nessun altro programma stia usando questa porta.")
        return

    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
    })

    authorization_url = AUTH_URL + "?" + query

    print("Server locale pronto.")
    print("Si aprirà il browser per il login TIDAL.")
    print("Autorizza l'applicazione solo se riconosci la tua app.")
    print("Non condividere codici OAuth o token.")
    print()

    threading.Timer(1.0, lambda: webbrowser.open(authorization_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nOperazione interrotta.")
        return
    finally:
        server.server_close()

    if "error" in result:
        print("Autorizzazione non riuscita:", result["error"])
        return

    code = result.get("code")
    if not code:
        print("ERRORE: non è stato ricevuto alcun codice.")
        return

    form = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }).encode("utf-8")

    request = urllib.request.Request(
        TOKEN_URL,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            token_data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print("ERRORE TIDAL durante lo scambio del codice:", exc.code)
        print(exc.read().decode("utf-8", errors="replace")[:1000])
        return
    except Exception as exc:
        print("ERRORE di connessione durante l'autorizzazione:", type(exc).__name__)
        return

    if not token_data.get("access_token"):
        print("ERRORE: TIDAL non ha restituito un access token.")
        print("Risposta ricevuta:", json.dumps(
            {k: v for k, v in token_data.items()
             if k not in ("access_token", "refresh_token")},
            ensure_ascii=False
        ))
        return

    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(
        json.dumps(token_data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("AUTORIZZAZIONE TIDAL RIUSCITA.")
    print("Token salvati localmente in:", TOKEN_FILE)
    print("I token non sono stati mostrati a schermo.")
    print("Nessuna playlist è stata letta, creata o modificata.")


if __name__ == "__main__":
    main()
