# server.py - extracción priorizada de imágenes Amazon (hiRes, large, colorImages...)
from flask import Flask, request, jsonify
from flask_cors import CORS
import requests
import re
import json
import logging
from urllib.parse import urlparse

app = Flask(__name__)
CORS(app)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.amazon.com/"
})

# patrones útiles
HIRES_RE = re.compile(r'"hiRes"\s*:\s*"([^"]+\.(?:jpg|jpeg|png|webp))"', re.IGNORECASE)
LARGE_RE = re.compile(r'"large"\s*:\s*"([^"]+\.(?:jpg|jpeg|png|webp))"', re.IGNORECASE)
DYN_IMG_RE = re.compile(r'data-a-dynamic-image\s*=\s*[\'"](\{.*?\})[\'"]', re.S | re.I)
JSON_BLOCK_KEYS_RE = re.compile(r'(?:"colorImages"|"imageBlockData"|"imageGalleryData")\s*:\s*(\{.*?\}|\[.*?\])', re.S | re.I)
GENERAL_IMG_URL_RE = re.compile(r'https?://[^\s"\'<>]+?\.(?:jpg|jpeg|png|webp)', re.IGNORECASE)

# helper: limpiar / normalizar url (convertir // => https:// y quitar fragmentos innecesarios)
def normalize_url(u: str) -> str:
    if not u:
        return u
    u = u.strip()
    if u.startswith("//"):
        u = "https:" + u
    # opcional: quitar parámetros que no afecten a la imagen (si quieres mantener querys, comenta esto)
    parts = urlparse(u)
    clean = parts._replace(query="").geturl()
    return clean

# helper: filtro para descartar cosas obvias (icons, thumbnails muy pequeñas o sprites)
def likely_product_image(u: str) -> bool:
    if not u: return False
    low_keywords = ['sprite', 'thumb', 'thumbnail', 'icon', 'logo', 'badge', 'pixel', 'author', 'fallback']
    lu = u.lower()
    for k in low_keywords:
        if k in lu:
            return False
    # preferir hosts de imágenes de amazon
    if any(host in lu for host in ['m.media-amazon.com', 'images-amazon.com', 'images-na.ssl-images-amazon.com', 'images-eu.ssl-images-amazon.com']):
        return True
    # si no es amazon, aún podría ser un CDN válido; aceptamos solo si parece camino de imagen /I/
    if '/images/I/' in u or '/images/' in u:
        return True
    return False

# extraer URLs desde un bloque JSON (simple búsqueda de URLs dentro del bloque)
def extract_urls_from_block(block: str):
    found = set()
    for m in GENERAL_IMG_URL_RE.finditer(block):
        url = normalize_url(m.group(0))
        if likely_product_image(url):
            found.add(url)
    return list(found)

@app.route("/fetch-amazon-images", methods=["POST"])
def fetch_amazon_images():
    data = request.get_json(force=True, silent=True) or {}
    raw_url = (data.get("url") or "").strip()
    if not raw_url:
        return jsonify({"error":"No URL provided"}), 400

    # normalizar esquema si falta
    if not raw_url.startswith("http://") and not raw_url.startswith("https://"):
        raw_url = "https://" + raw_url

    logging.info("Fetching %s", raw_url)
    try:
        resp = session.get(raw_url, timeout=15, allow_redirects=True)
        resp.raise_for_status()
        html = resp.text

        images_ordered = []
        seen = set()

        # 1) Buscar hiRes (máxima prioridad)
        for m in HIRES_RE.finditer(html):
            url = normalize_url(m.group(1))
            if url not in seen and likely_product_image(url):
                seen.add(url); images_ordered.append(url)

        # 2) Buscar large
        for m in LARGE_RE.finditer(html):
            url = normalize_url(m.group(1))
            if url not in seen and likely_product_image(url):
                seen.add(url); images_ordered.append(url)

        # 3) Buscar data-a-dynamic-image (JSON-like) -> keys son urls
        for m in DYN_IMG_RE.finditer(html):
            try:
                block = m.group(1)
                data_json = json.loads(block)
                # keys son URLs
                for k in data_json.keys():
                    url = normalize_url(k)
                    if url not in seen and likely_product_image(url):
                        seen.add(url); images_ordered.append(url)
            except Exception:
                # si parse falla, extraer por regex del bloque
                for u in extract_urls_from_block(m.group(1)):
                    if u not in seen:
                        seen.add(u); images_ordered.append(u)

        # 4) Buscar bloques JSON comunes (colorImages, imageBlockData, imageGalleryData)
        for m in JSON_BLOCK_KEYS_RE.finditer(html):
            block = m.group(1)
            for u in extract_urls_from_block(block):
                if u not in seen:
                    seen.add(u); images_ordered.append(u)

        # 5) Como fallback, buscar todas las URLs de imagen pero filtrando repeats y miniaturas obvias
        if not images_ordered:
            candidates = []
            for m in GENERAL_IMG_URL_RE.finditer(html):
                url = normalize_url(m.group(0))
                if likely_product_image(url) and url not in seen:
                    seen.add(url); candidates.append(url)
            images_ordered.extend(candidates)

        # limitar número de imágenes devueltas (ajusta si quieres más)
        MAX = 40
        images_ordered = images_ordered[:MAX]

        logging.info("Found %d product images for %s", len(images_ordered), raw_url)
        return jsonify({"images": images_ordered, "count": len(images_ordered)})

    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        detail = {"error":"http_error", "status": status, "detail": str(e), "body_preview": (e.response.text[:1000] if e.response is not None else "")}
        logging.error("HTTP error fetching %s: %s", raw_url, detail)
        return jsonify(detail), (status if status and (100 < status < 600) else 502)
    except requests.exceptions.Timeout as e:
        logging.error("Timeout fetching %s: %s", raw_url, e)
        return jsonify({"error":"timeout","detail":str(e)}), 504
    except requests.exceptions.RequestException as e:
        logging.error("RequestException fetching %s: %s", raw_url, e)
        return jsonify({"error":"request_exception","detail":str(e)}), 502
    except Exception as e:
        logging.exception("Unexpected error")
        return jsonify({"error":"internal","detail":str(e)}), 500

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
