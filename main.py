from fastapi import FastAPI, Response, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from datetime import datetime, timezone
import json
import os
from typing import List, Dict
import requests
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
import io
from PIL import Image as PILImage
from concurrent.futures import ThreadPoolExecutor
import base64

# Recupera il token in sicurezza senza scriverlo nel codice
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
REPO_NAME = "DomenicoTAO/supreme-fiesta"
DATA_FILE = "data.json"

app = FastAPI()

# Permette al deckbuilder web (GitHub Pages) di chiamare il server dal browser.
# L'app Kodular non è un browser e non ne è toccata.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://domenicotao.github.io"],
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type"],
)

# Campi facoltativi aggiunti dal deckbuilder web (l'app Kodular non li manda)
CAMPI_EXTRA = ["archetipo", "autore", "note"]

class PrintRequest(BaseModel):
    image_urls: List[str]

@app.post("/generate-pdf")
async def generate_pdf(request: PrintRequest):
    pdf_buffer = io.BytesIO()
    # A4 è 595x842 punti
    c = canvas.Canvas(pdf_buffer, pagesize=A4)

    # Larghezza e altezza totale A4
    page_w, page_h = A4

    # Dimensioni carta (es. 63mm x 88mm = 178pt x 250pt circa)
    # Regola questi valori se le tue carte hanno dimensioni diverse
    card_w = 178
    card_h = 250

    # Calcolo per centrare la griglia 3x3
    grid_w = card_w * 3
    grid_h = card_h * 3    
    offset_x = (page_w - grid_w) / 2
    offset_y = (page_h - grid_h) / 2

    # Scarica ogni immagine diversa una sola volta, in parallelo (prima erano 30 download in fila)
    def scarica(url):
        for _ in range(2):
            try:
                r = requests.get(url, timeout=20)
                if r.ok and r.content:
                    return url, r.content
            except Exception:
                pass
        return url, None
    with ThreadPoolExecutor(max_workers=8) as ex:
        scaricate = dict(ex.map(scarica, list(dict.fromkeys(request.image_urls))))

    # Ogni immagine diventa un JPEG compresso (le PNG grandi facevano PDF enormi) e viene riusata per le copie
    # Le immagini con trasparenza (PNG) restano PNG con il canale alfa, così nel PDF le zone trasparenti restano trasparenti
    # (servono per la stampa su carta adesiva trasparente); prima diventavano nere
    def comprimi(dati):
        im = PILImage.open(io.BytesIO(dati))
        if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA"); im.thumbnail((750, 1050))
            if im.getchannel("A").getextrema()[0] < 255:
                out = io.BytesIO(); im.save(out, "PNG"); out.seek(0)
                return ImageReader(out)
        im = im.convert("RGB")
        im.thumbnail((750, 1050))
        out = io.BytesIO(); im.save(out, "JPEG", quality=88); out.seek(0)
        return ImageReader(out)
    immagini = {}
    for url, dati in scaricate.items():
        if dati:
            try: immagini[url] = comprimi(dati)
            except Exception: pass

    for i, url in enumerate(request.image_urls):
        # Ogni 9 immagini, se non è la prima, aggiungiamo una nuova pagina
        if i > 0 and i % 9 == 0:
            c.showPage()

        try:
            img = immagini[url]

            # Calcolo posizione all'interno della pagina corrente (modulo 9)
            pos_in_page = i % 9
            col = pos_in_page % 3
            row = 2 - (pos_in_page // 3)

            # x, y partono dal basso a sinistra
            # Puoi cambiare 30, 50 per spostare l'intero blocco di carte
            x = offset_x + (col * card_w)
            y = offset_y + (row * card_h)

            c.drawImage(img, x, y, width=card_w, height=card_h, mask="auto")
        except Exception:
            continue

    c.showPage()
    c.save()
    pdf_buffer.seek(0)
    return Response(content=pdf_buffer.read(), media_type="application/pdf")

# Funzione helper per caricare/salvare
def load_data():
    url = f"https://api.github.com/repos/{REPO_NAME}/contents/{DATA_FILE}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    response = requests.get(url, headers=headers)
    if response.status_code == 200:
        content = response.json().get("content")
        return json.loads(base64.b64decode(content).decode())
    return {}

def save_data(data):
    url = f"https://api.github.com/repos/{REPO_NAME}/contents/{DATA_FILE}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}

    # Tentiamo di recuperare lo SHA del file esistente
    response = requests.get(url, headers=headers)
    sha = response.json().get("sha") if response.status_code == 200 else None

    content = json.dumps(data, indent=4)
    content_encoded = base64.b64encode(content.encode()).decode()

    payload = {
        "message": "Aggiornamento data.json automatico",
        "content": content_encoded
    }

    # Se avevamo uno SHA, lo aggiungiamo al payload per sovrascrivere
    if sha:
        payload["sha"] = sha

    requests.put(url, headers=headers, json=payload)

@app.post("/save-list")
async def save_list(item: Dict):
    # item conterrà: {"name": "...", "color": "...", "vcm": "...", "urls": [...], "imgs": [...]}
    data = load_data()
    name = item.get("name")

    # Questo print apparirà nei log di Render
    print(f"DEBUG: Ricevuta richiesta di salvataggio per la lista: {name}")
    print(f"DEBUG: Contenuto ricevuto: {item}")

    # Controllo se il nome è già presente nel dizionario (data)
    if name in data:
        print(f"DEBUG: ERRORE - Il nome {name} esiste già.")
        # Questo forza il server a rispondere 400 Bad Request
        raise HTTPException(status_code=400, detail="Il nome della lista esiste già!")

    # Se non esiste, procediamo al salvataggio
    data[name] = componi_lista(item)
    save_data(data)
    print(f"DEBUG: Salvataggio effettuato con successo per: {name}")
    return {"detail": "Lista salvata con successo"}

def componi_lista(item, vecchia=None):
    # Campi di sempre (usati anche dall'app Kodular)
    lista = {
        "color": item.get("color"),
        "vcm": item.get("vcm"),
        "urls": item.get("urls"),
        "imgs": item.get("imgs")
    }
    # Campi del deckbuilder web: solo se presenti, così le liste dell'app restano uguali
    for campo in CAMPI_EXTRA:
        valore = item.get(campo, (vecchia or {}).get(campo))
        if valore not in (None, ""):
            lista[campo] = valore
    if any(campo in item for campo in CAMPI_EXTRA):
        lista["data"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return lista

@app.put("/update-list")
async def update_list(item: Dict):
    # Sovrascrive una lista esistente. Per rinominarla: "original_name" = nome vecchio, "name" = nome nuovo.
    data = load_data()
    name = item.get("name")
    original = item.get("original_name") or name
    if not name:
        raise HTTPException(status_code=400, detail="Manca il nome della lista")
    if original not in data:
        raise HTTPException(status_code=404, detail="Lista non trovata")
    if name != original and name in data:
        raise HTTPException(status_code=400, detail="Il nome della lista esiste già!")

    vecchia = data[original]
    # Ricostruisce il dizionario mantenendo la posizione della lista
    nuovo = {}
    for k, v in data.items():
        if k == original:
            nuovo[name] = componi_lista(item, vecchia)
        else:
            nuovo[k] = v
    save_data(nuovo)
    print(f"DEBUG: Lista aggiornata: {original} -> {name}")
    return {"detail": "Lista aggiornata con successo"}

@app.get("/list-names")
async def list_names():
    data = load_data()
    # Restituiamo una lista di oggetti con nome e tipo
    raw_list = [{"name": k, "color": v["color"], "vcm": v["vcm"]} for k, v in data.items()]
    return sorted(raw_list, key=lambda x: x['color'])

@app.get("/get-list")
async def get_list(name: str):
    data = load_data()
    # Controlla se la lista esiste
    if name in data:
        return data[name]  # Restituisce il dizionario {"type": "...", "urls": [...]}
    else:
        return {"error": "Lista non trovata"}, 404

@app.delete("/delete-list/{name}")
async def delete_list(name: str):
    data = load_data()
    if name in data:
        del data[name]
        save_data(data)
        print(f"DEBUG: Eliminata lista: {name}")
        return {"detail": f"Lista '{name}' eliminata con successo"}
    else:
        print(f"DEBUG: ERRORE - Tentativo di eliminare lista inesistente: {name}")
        raise HTTPException(status_code=404, detail="Lista non trovata")