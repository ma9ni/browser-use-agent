"""Résolution des reCAPTCHA TLScontact via reCognizer.

reCognizer 1.4 est conservé pour ses modèles (YOLO/CLIP/CLIPSeg), mais sa
boucle de résolution est adaptée pour corriger ses faiblesses observées :

1. Libellés français normalisés vers les classes anglaises et envoyés sous
   forme canonique (reCognizer ne lit que le premier mot après "with").
2. Taille de grille lue dans le DOM (9 ou 16) et tuiles capturées en pleine
   résolution depuis l'image payload de reCAPTCHA (évite les grilles 8/15).
3. Canaux RGB rétablis avant CLIP/CLIPSeg : reCognizer leur transmet du BGR,
   ce qui rendait les catégories CLIP (passage piéton, escalier...) aveugles.
4. Grilles périmées évitées : après reload/skip, on attend un vrai nouveau défi
   au lieu de réanalyser et soumettre l'ancienne grille en boucle.
5. Bouton "Ignorer" cliqué quand la grille ne contient réellement aucune cible.
6. Défis dynamiques : on attend le remplacement complet des tuiles cliquées
   avant de réanalyser, et on traite "Veuillez également vérifier les nouvelles
   images" (rc-imageselect-error-dynamic-more) en poursuivant l'analyse au lieu
   de recharger ou de soumettre une grille périmée.
7. Tuiles lues depuis leurs URLs payload (sprite + images `&id=` des tuiles
   remplacées) : une capture d'écran pendant l'animation de fondu renvoyait une
   tuile délavée que les modèles ne reconnaissaient plus.
"""

import asyncio
import concurrent.futures
import os
import sys
import threading
import unicodedata
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np


_FRENCH_LABELS = {
    "velos": "bicycle",
    "velo": "bicycle",
    "bicyclettes": "bicycle",
    "bateaux": "boat",
    "bateau": "boat",
    "ponts": "bridge",
    "pont": "bridge",
    "autobus": "bus",
    "bus": "bus",
    "voitures": "car",
    "voiture": "car",
    "vehicules": "car",
    "vehicule": "car",
    "cheminees": "chimney",
    "cheminee": "chimney",
    "passages pietons": "crosswalk",
    "passages pour pietons": "crosswalk",
    "passage pietons": "crosswalk",
    "passage pour pietons": "crosswalk",
    "borne d'incendie": "fire hydrant",
    "bornes d'incendie": "fire hydrant",
    "borne incendie": "fire hydrant",
    "bornes incendie": "fire hydrant",
    "bouche d'incendie": "fire hydrant",
    "bouches d'incendie": "fire hydrant",
    "motos": "motorcycle",
    "moto": "motorcycle",
    "motocyclettes": "motorcycle",
    "montagnes": "mountain",
    "montagne": "mountain",
    "collines": "mountain",
    "colline": "mountain",
    "palmiers": "palm tree",
    "palmier": "palm tree",
    "escaliers": "stair",
    "escalier": "stair",
    "taxis": "taxi",
    "taxi": "taxi",
    "feux de circulation": "traffic light",
    "feux": "traffic light",
    "feu": "traffic light",
    "feu de circulation": "traffic light",
    "feux tricolores": "traffic light",
    "feu tricolore": "traffic light",
    "feux de signalisation": "traffic light",
    "feu de signalisation": "traffic light",
    "tracteurs": "tractor",
    "tracteur": "tractor",
}

# Taille de grille attendue par catégorie, observée sur les CAPTCHA TLScontact.
# 3x3 = 9 tuiles (grille simple), 4x4 = 16 tuiles (grille "area"/dense).
# Cette table sert d'a priori UNIQUEMENT quand le DOM ne permet pas de compter
# les tuiles. Le nombre de tuiles réellement présentes dans le DOM reste
# prioritaire, car reCAPTCHA peut servir les deux tailles pour un même libellé.
CAPTCHA_EXPECT_TILES = {
    "bus": 9,
    "car": 9,
    "taxi": 9,
    "boat": 9,
    "fire hydrant": 9,
    "traffic light": 16,
    "bicycle": 16,
    "motorcycle": 16,
    "crosswalk": 16,
    "tractor": 16,
    "bridge": 16,
    "chimney": 16,
    "mountain": 16,
    "palm tree": 16,
    "stair": 16,
}

# Alias conservé pour le suivi produit (todo.md / Phase 5).
CAPTCHA_CATEGORIES = CAPTCHA_EXPECT_TILES

VALID_GRID_SIZES = (9, 16)

_MODELS_LOCK = threading.Lock()
_MODELS_READY = False


class _InlineExecutor:
    """Exécuteur minimal utilisé uniquement pendant l'import de reCognizer."""

    def __init__(self, *args, **kwargs):
        pass

    def submit(self, function, *args, **kwargs):
        future = concurrent.futures.Future()
        try:
            future.set_result(function(*args, **kwargs))
        except BaseException as error:
            future.set_exception(error)
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        pass


def _normalize_text(value: str) -> str:
    """Minuscule, sans accents, apostrophes normalisées et espaces compactés."""
    plain = unicodedata.normalize("NFKD", str(value or "").casefold())
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    plain = plain.replace("’", "'").replace("‘", "'")
    return " ".join(plain.split())


def _english_challenge_label(prompt: str) -> str:
    """Traduit un libellé reCAPTCHA français vers la classe reCognizer anglaise."""
    plain = _normalize_text(prompt)
    # Les libellés les plus longs d'abord : "feux de circulation" doit gagner
    # sur un éventuel libellé plus court contenu dans le même prompt.
    for french, english in sorted(
        _FRENCH_LABELS.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if french in plain:
            return english
    return prompt


def _canonical_challenge_label(prompt: str) -> str:
    """Retourne le label anglais canonique envoyé à reCognizer.

    reCognizer ne sait extraire que le premier mot après "with" dans une phrase
    complète ("Select all images with a fire hydrant" → "fire"). On lui envoie
    donc directement le label normalisé ("fire hydrant", "traffic light", ...).
    """
    english = _english_challenge_label(prompt)
    plain = _normalize_text(english)
    for label in sorted(CAPTCHA_EXPECT_TILES, key=len, reverse=True):
        if label in plain:
            return label
    return plain


def _expected_tiles_for_prompt(prompt: str) -> Optional[int]:
    """Taille de grille attendue (9/16) pour ce prompt, ou None si inconnue."""
    return CAPTCHA_EXPECT_TILES.get(_canonical_challenge_label(prompt))


def _choose_grid_candidates(
    detected: Optional[int], expected: Optional[int]
) -> List[int]:
    """Ordonne les tailles de grille à tenter.

    - Si le DOM a donné une taille valide (9/16), elle est fiable : on ne tente
      qu'elle et on laisse le retry charger un nouveau CAPTCHA en cas d'échec.
    - Sinon, on tente l'a priori de la catégorie puis l'autre taille
      (fallback intelligent 9 ↔ 16).
    """
    if detected in VALID_GRID_SIZES:
        return [detected]

    ordered: List[int] = []
    if expected in VALID_GRID_SIZES:
        ordered.append(expected)
    # Fallback : tenter l'autre taille si la première échoue.
    for size in (16, 9):
        if size not in ordered:
            ordered.append(size)
    return ordered


_SKIP_LABELS = {"ignorer", "skip", "passer", "sauter", "ignorar", "omitir"}


def _is_skip_label(text: str) -> bool:
    """True si le bouton de validation est en réalité un bouton "Ignorer".

    reCAPTCHA remplace "Valider" par "Ignorer" pour les défis (souvent
    dynamiques) dont la grille courante ne contient aucune cible : cliquer ce
    bouton est alors la bonne action, au lieu de recharger indéfiniment.
    """
    return _normalize_text(text) in _SKIP_LABELS


def _selected_indices(response: Sequence[bool]) -> List[int]:
    """Indices des tuiles retenues par reCognizer."""
    return [index for index, match in enumerate(response) if match]


def _selection_is_valid(response: Sequence[bool], expected_tiles: int) -> bool:
    """Valide une réponse reCognizer avant de cliquer.

    On exige la bonne longueur (9/16) et au moins une tuile sélectionnée. Cela
    évite les réponses tronquées du type "6 cases pour 9" ou "0 case" qui
    mènent systématiquement à un échec du CAPTCHA.
    """
    if expected_tiles not in VALID_GRID_SIZES:
        return False
    if len(response) != expected_tiles:
        return False
    return any(bool(match) for match in response)


_NOISY_TILE_LAPLACIAN_VAR = 8000.0


def _tile_noise_levels(images: Sequence[bytes]) -> List[float]:
    """Mesure le bruit haute fréquence de chaque tuile (variance du Laplacien).

    Pendant certaines transitions, reCAPTCHA sert des tuiles « neige »
    (bruit sel-et-poivre) : les modèles n'y voient aucun objet. On les repère
    pour les remplacer par une capture d'écran, qui est propre.
    """
    try:
        import cv2
    except ImportError:
        return []
    levels: List[float] = []
    for data in images:
        array = cv2.imdecode(
            np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR
        )
        if array is None or not array.size:
            levels.append(0.0)
            continue
        gray = cv2.cvtColor(array, cv2.COLOR_BGR2GRAY)
        levels.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
    return levels


def _merge_repaired_tiles(
    images: Sequence[bytes],
    screenshots: Sequence[bytes],
    noisy: Sequence[int],
) -> List[bytes]:
    """Remplace les tuiles bruitées par leur capture d'écran si plus propre.

    Les captures ont une autre taille que les payloads : le résultat est
    réharmonisé, sinon ``create_image_grid`` casse.
    """
    if not noisy:
        return _uniform_tile_images(images)
    normalized = _uniform_tile_images(screenshots)
    old_levels = _tile_noise_levels(images)
    new_levels = _tile_noise_levels(normalized)
    final = list(images)
    for index in noisy:
        if index >= len(normalized) or index >= len(new_levels):
            continue
        if index >= len(old_levels):
            continue
        if new_levels[index] < old_levels[index]:
            final[index] = normalized[index]
    return _uniform_tile_images(final)


def _veto_tiles_below(
    selected: Sequence[int],
    scores: Sequence[float],
    floor: float,
    allow_empty: bool = False,
) -> List[int]:
    """Retourne les tuiles restantes dont le score atteint ``floor``.

    Si aucune tuile ne survit (CLIP s'est trompé), la sélection d'origine est
    conservée, sauf si ``allow_empty`` est vrai : sur un tour dynamique, un
    remplacement sans cible est un cas légitime.
    """
    kept = [
        index
        for index in selected
        if 0 <= index < len(scores) and scores[index] >= floor
    ]
    if not kept and not allow_empty:
        return list(selected)
    return kept


def _split_grid_image(image, tile_count: int) -> List[bytes]:
    """Découpe une capture de grille en exactement ``tile_count`` tuiles JPEG."""
    if tile_count not in VALID_GRID_SIZES:
        raise ValueError(
            f"Taille de grille invalide : {tile_count} (attendu 9 ou 16)."
        )

    try:
        import cv2
    except ImportError as exc:  # pragma: no cover - dépendance de reCognizer
        raise RuntimeError(
            "OpenCV est requis pour découper la grille reCAPTCHA."
        ) from exc

    if isinstance(image, (bytes, bytearray)):
        buffer = np.frombuffer(image, dtype=np.uint8)
        array = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
    else:
        array = np.asarray(image)

    if array is None or array.ndim < 2 or array.shape[0] == 0 or array.shape[1] == 0:
        raise ValueError("Impossible de décoder l'image de la grille CAPTCHA.")

    tiles_per_row = int(round(tile_count ** 0.5))
    height, width = array.shape[:2]
    tile_height, tile_width = height // tiles_per_row, width // tiles_per_row
    if tile_height == 0 or tile_width == 0:
        raise ValueError(
            f"Image trop petite ({width}x{height}) pour {tile_count} tuiles."
        )

    tiles: List[bytes] = []
    for row in range(tiles_per_row):
        for column in range(tiles_per_row):
            tile = array[
                row * tile_height : (row + 1) * tile_height,
                column * tile_width : (column + 1) * tile_width,
            ]
            success, encoded = cv2.imencode(".jpg", tile)
            if not success:
                raise RuntimeError("Encodage JPEG d'une tuile CAPTCHA impossible.")
            tiles.append(encoded.tobytes())

    return tiles


def _assemble_grid_tiles(
    payloads: dict, srcs: Sequence[str], tile_count: int
) -> Optional[List[bytes]]:
    """Reconstruit les tuiles ordonnées à partir des images payload.

    reCAPTCHA sert un sprite unique pour une grille statique, puis des images
    dédiées (``...&id=...``) pour les tuiles remplacées en mode dynamique. En
    récupérant chaque URL au lieu de faire une capture d'écran, on obtient les
    pixels exacts : une capture pendant l'animation de fondu renvoie une tuile
    délavée que CLIP ne reconnaît plus.
    """
    if tile_count not in VALID_GRID_SIZES:
        raise ValueError(
            f"Taille de grille invalide : {tile_count} (attendu 9 ou 16)."
        )

    import cv2

    decoded = {}
    for src, data in payloads.items():
        if not data:
            continue
        array = cv2.imdecode(
            np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR
        )
        if array is not None and array.size:
            decoded[src] = array
    if not decoded:
        return None

    occurrences: dict = {}
    for src in srcs:
        occurrences[src] = occurrences.get(src, 0) + 1

    tiles_per_row = int(round(tile_count ** 0.5))
    tiles: List[bytes] = []
    for index, src in enumerate(srcs):
        array = decoded.get(src)
        if array is None:
            return None
        if occurrences.get(src, 0) > 1:
            # Même URL pour plusieurs cases : c'est le sprite de la grille.
            height, width = array.shape[:2]
            tile_height, tile_width = (
                height // tiles_per_row,
                width // tiles_per_row,
            )
            if tile_height < 20 or tile_width < 20:
                return None
            row, column = divmod(index, tiles_per_row)
            tile = array[
                row * tile_height : (row + 1) * tile_height,
                column * tile_width : (column + 1) * tile_width,
            ]
        else:
            # URL propre à une seule case : l'image *est* la tuile.
            tile = array
        success, encoded = cv2.imencode(".jpg", tile)
        if not success:
            return None
        tiles.append(encoded.tobytes())
    return tiles


def _uniform_tile_images(images: Sequence[bytes]) -> List[bytes]:
    """Aligne toutes les tuiles sur une taille commune.

    Les défis dynamiques peuvent renvoyer des images de tailles différentes, ce
    qui casse ``create_image_grid`` (YOLO/CLIPSeg). On rééchantillonne sur la
    taille la plus fréquente pour garantir une grille homogène.
    """
    if not images:
        return []

    try:
        import io
        from collections import Counter

        from PIL import Image

        decoded = [Image.open(io.BytesIO(data)).convert("RGB") for data in images]
        target = Counter(image.size for image in decoded).most_common(1)[0][0]
        resample = getattr(Image, "Resampling", Image).LANCZOS
        normalized: List[bytes] = []
        for image in decoded:
            if image.size != target:
                image = image.resize(target, resample)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=92)
            normalized.append(buffer.getvalue())
        return normalized
    except Exception:
        return list(images)


def _save_challenge_debug(
    tile_images: Sequence[bytes],
    prompt: str,
    grid_size: int,
    selected: Sequence[int],
) -> None:
    """Sauvegarde une grille CAPTCHA annotée pour le diagnostic (opt-in).

    Activé uniquement via ``RECAPTCHA_DEBUG_DIR=/chemin`` dans l'environnement.
    """
    debug_dir = os.getenv("RECAPTCHA_DEBUG_DIR", "").strip()
    if not debug_dir or not tile_images:
        return

    try:
        import datetime
        import io
        import json
        import re

        from PIL import Image, ImageDraw

        tiles = [Image.open(io.BytesIO(data)).convert("RGB") for data in tile_images]
        columns = int(round(grid_size ** 0.5))
        width, height = tiles[0].size
        gap = 6
        canvas = Image.new(
            "RGB",
            (
                columns * width + (columns - 1) * gap,
                columns * height + (columns - 1) * gap,
            ),
            "white",
        )
        draw = ImageDraw.Draw(canvas)
        chosen = set(selected)
        for index, tile in enumerate(tiles):
            row, column = divmod(index, columns)
            x = column * (width + gap)
            y = row * (height + gap)
            canvas.paste(tile, (x, y))
            color = "green" if index in chosen else "red"
            draw.rectangle([x, y, x + width - 1, y + height - 1], outline=color, width=3)
            draw.text((x + 5, y + 5), str(index + 1), fill=color)

        path = Path(debug_dir)
        path.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_prompt = re.sub(r"[^a-z0-9]+", "_", _normalize_text(prompt))[:40]
        image_path = path / f"{stamp}_{safe_prompt}_{grid_size}_{len(chosen)}.png"
        canvas.save(image_path)
        image_path.with_suffix(".json").write_text(
            json.dumps(
                {
                    "prompt": prompt,
                    "canonical_label": _canonical_challenge_label(prompt),
                    "grid_size": grid_size,
                    "selected_indices": list(selected),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"🧩 [DEBUG] Challenge sauvegardé : {image_path}")
    except Exception as exc:  # pragma: no cover - diagnostic uniquement
        print(f"⚠️  [DEBUG] Sauvegarde du challenge impossible : {exc}")


def _prepare_recognizer_models() -> None:
    """Termine les chargements concurrents puis recrée YOLO dans un état CPU valide."""
    global _MODELS_READY
    if _MODELS_READY:
        return

    with _MODELS_LOCK:
        if _MODELS_READY:
            return

        # reCognizer 1.4 démarre YOLO, CLIP et CLIPSeg dans cinq threads dès
        # l'import. Torch 2.15 peut alors construire YOLO pendant le contexte
        # "meta" de Transformers. L'import séquentiel supprime cette course.
        original_executor = concurrent.futures.ThreadPoolExecutor
        try:
            if "recognizer.components.detector" not in sys.modules:
                concurrent.futures.ThreadPoolExecutor = _InlineExecutor
            from recognizer.components.detector import detection_models
        finally:
            concurrent.futures.ThreadPoolExecutor = original_executor

        from ultralytics import YOLO

        for loading_future in detection_models.loading_futures:
            loading_future.result()
        # reCognizer 1.4 initialise YOLO en parallèle de Transformers. Avec les
        # versions récentes de Torch, cette course peut laisser des tenseurs
        # temporaires sur le device "meta". Un rechargement séquentiel les évite.
        detection_models.yolo_model = YOLO("yolov8m-seg.pt")
        detection_models.yolo_model.predict(
            np.zeros((64, 64, 3), dtype=np.uint8),
            device="cpu",
            verbose=False,
        )
        _MODELS_READY = True


async def solve_recaptcha(page) -> str:
    """Résout le widget sur la page existante et retourne son jeton validé."""
    model_cache = Path(__file__).resolve().parents[1] / ".model-cache"
    os.environ.setdefault("HF_HOME", str(model_cache / "huggingface"))
    os.environ.setdefault("YOLO_CONFIG_DIR", str(model_cache / "ultralytics"))
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")

    _prepare_recognizer_models()

    from recognizer import Detector
    from recognizer.agents.playwright import AsyncChallenger
    from recognizer.components.detector import ClipDetector

    class RGBClipDetector(ClipDetector):
        """Corrige l'ordre des canaux avant CLIP/CLIPSeg.

        reCognizer décode les tuiles en BGR (format attendu par YOLO) puis les
        transmet telles quelles aux modèles HuggingFace, qui attendent du RGB.
        Résultat : les catégories CLIP (passage piéton, escalier, tracteur,
        taxi...) étaient quasi systématiquement manquées.
        """

        def detect_image(self, images, task_type):
            rgb_images = [
                np.ascontiguousarray(np.asarray(image)[:, :, ::-1])
                for image in images
            ]
            return super().detect_image(rgb_images, task_type)

    class FrenchAwareDetector(Detector):
        def __init__(self) -> None:
            super().__init__()
            self.clip_detector = RGBClipDetector()

        def detect(self, prompt, images, area_captcha=None):
            # On envoie directement le label canonique : reCognizer ne sait pas
            # extraire un label multi-mots depuis une phrase complète.
            return super().detect(
                _canonical_challenge_label(prompt), images, area_captcha
            )

        # Seuils CLIP par tuile calibrés sur de vraies grilles TLScontact.
        # Ils ne servent qu'à AJOUTER des cibles que YOLO a manquées, jamais à
        # en retirer. Ex. mesuré : borne d'incendie 0.99 (vraie) vs 0.01 (vide),
        # bus 0.998 (vrai) vs 0.24 (enseigne), voiture 0.63 vs 0.1,
        # feu de circulation 0.65 (lampadaire !) vs 1.0 (vrai feu).
        clip_tile_floors = {
            "fire hydrant": 0.50,
            "bus": 0.40,
            "car": 0.50,
            "traffic light": 0.80,
        }

        # Seuils sous lesquels une tuile déjà retenue par YOLO est écartée.
        # Sur les grilles 16 cases, YOLO fusionne plusieurs scènes en une seule
        # détection : son masque déborde alors sur les tuiles voisines (pavé,
        # ombre, grille d'égout). CLIP classe chaque tuile indépendamment et
        # sépare nettement ces faux positifs. Mesures réelles :
        #   bus 0.87–1.0 (vrai) vs ≤0.07 (pavé/enseigne)
        #   borne 0.40–0.69 (vraie) vs ≤0.03
        #   voiture 0.63–0.95 (vraie) vs ≤0.10
        #   moto 0.27–1.0 (vraie) vs 0.01
        # Ces scores ne servent que de veto : si le veto vide la sélection, on
        # conserve la détection YOLO d'origine (aucun clic perdu par prudence).
        clip_tile_veto_floors = {
            "bus": 0.20,
            "car": 0.25,
            "fire hydrant": 0.20,
            "motorcycle": 0.15,
        }

        def clip_tile_scores(self, prompt, images):
            """Score CLIP de la classe demandée pour chaque tuile (None si échec)."""
            label = _canonical_challenge_label(prompt)
            try:
                import io

                from PIL import Image
                from torch import no_grad

                from recognizer.components.detector import detection_models

                clip = self.clip_detector
                rgb_images = [
                    np.ascontiguousarray(
                        np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
                    )
                    for data in images
                ]
                inputs = detection_models.vit_processor(
                    text=clip.all_labels,
                    images=rgb_images,
                    return_tensors="pt",
                    padding=True,
                )
                with no_grad():
                    outputs = detection_models.vit_model(**inputs)
                probs = outputs.logits_per_image.softmax(dim=1).tolist()
                index = clip.plain_labels.index(label)
                return [float(prob[index]) for prob in probs]
            except Exception:
                return None

        def detect_clip_tiles(
            self, prompt, images, floor_scale: float = 1.0, scores=None
        ):
            """Classe chaque tuile avec CLIP-ViT, en complément de YOLO.

            YOLO combine les 9/16 tuiles en une seule image : les petits objets
            (borne d'incendie, bus lointain) passent sous son seuil. CLIP
            appliqué tuile par tuile les retrouve avec une marge nette.
            ``scores`` permet de réutiliser le calcul du veto (une seule passe).
            """
            floor = self.clip_tile_floors.get(_canonical_challenge_label(prompt))
            if floor is None:
                return []
            if scores is None:
                scores = self.clip_tile_scores(prompt, images)
            if not scores:
                return []
            cutoff = floor * floor_scale
            return [
                position
                for position, score in enumerate(scores)
                if score >= cutoff
            ]

        def veto_clip_tiles(
            self, prompt, images, selected, allow_empty=False, scores=None
        ):
            """Écarte les tuiles retenues par YOLO mais rejetées par CLIP.

            Utilisé à chaque analyse non relâchée : YOLO fusionne souvent
            plusieurs scènes et son masque déborde sur les tuiles voisines. Un
            remplacement dynamique peut aussi être un leurre sans cible, d'où
            ``allow_empty`` : sur ces tours, une sélection vide est valide.
            En cas de veto trop agressif, reCAPTCHA répond « sélectionnez
            toutes les images » / « vérifiez les nouvelles images » ; le veto
            est alors désactivé pour ce défi et la cible est rétablie.
            """
            label = _canonical_challenge_label(prompt)
            floor = self.clip_tile_veto_floors.get(label)
            if floor is None or not selected:
                return list(selected)
            if scores is None:
                scores = self.clip_tile_scores(prompt, images)
            if not scores or max(selected) >= len(scores):
                return list(selected)
            kept = _veto_tiles_below(selected, scores, floor, allow_empty)
            dropped = sorted(set(selected) - set(kept))
            if dropped:
                print(
                    "🧹 [GRID] CLIP écarte les cases "
                    f"{[index + 1 for index in dropped]} "
                    f"(score < {floor:.2f})."
                )
            return kept

        def detect_relaxed(self, prompt, images, area_captcha=None, scores=None):
            """Détection de secours après « sélectionnez toutes les images ».

            reCAPTCHA vient de signaler qu'au moins une tuile manque. On
            privilégie donc le rappel : seuil CLIP abaissé et seuils CLIP par
            tuile réduits.
            """
            label = _canonical_challenge_label(prompt)
            extras = set()
            clip = self.clip_detector
            threshold = clip.thresholds.get(label)
            if threshold is not None:
                try:
                    clip.thresholds[label] = max(0.05, threshold - 0.18)
                    response, _ = self.detect(prompt, images, area_captcha)
                    extras.update(_selected_indices(response))
                except Exception:
                    pass
                finally:
                    clip.thresholds[label] = threshold
            # Pas d'union CLIPSeg ici : sur une grille 3x3 son masque couvre
            # souvent presque toute l'image et provoque des faux positifs.
            extras.update(
                self.detect_clip_tiles(
                    prompt, images, floor_scale=0.75, scores=scores
                )
            )
            return sorted(extras)

    class GridChallenger(AsyncChallenger):
        """Boucle de résolution robuste (freshness, skip, tuiles pleine résolution)."""

        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.max_challenges = max(
                1, int(os.getenv("RECAPTCHA_MAX_CHALLENGES", "18"))
            )
            self.max_dynamic_rounds = max(
                1, int(os.getenv("RECAPTCHA_MAX_DYNAMIC_ROUNDS", "6"))
            )

        def _find_bframe(self):
            for frame in self.page.frames:
                try:
                    if "bframe" in (frame.url or ""):
                        return frame
                except Exception:
                    continue
            return None

        async def _read_prompt(self, frame) -> Optional[str]:
            for selector in (".rc-imageselect-instructions strong", "//strong"):
                try:
                    text = await frame.locator(selector).first.text_content(
                        timeout=2000
                    )
                except Exception:
                    continue
                if text and text.strip():
                    return text.strip()
            return None

        async def _tile_count(self, frame) -> int:
            try:
                return await frame.locator(".rc-imageselect-tile").count()
            except Exception:
                return 0

        async def _tile_srcs(self, frame) -> List[str]:
            try:
                srcs = await frame.evaluate(
                    "() => Array.from(document.querySelectorAll("
                    "'.rc-imageselect-tile img')).map("
                    "img => img.currentSrc || img.src || '')"
                )
            except Exception:
                return []
            return [src for src in srcs if src]

        async def _click_selector(self, frame, selector: str) -> bool:
            try:
                await frame.locator(selector).click(timeout=4000)
                return True
            except Exception as exc:
                print(
                    f"⚠️  [GRID] Clic impossible sur {selector} "
                    f"({type(exc).__name__}: {exc})."
                )
                return False

        async def _fetch_bytes(self, url: str, timeout_ms: int = 15000):
            """Récupère une image payload avec les cookies de la page."""
            try:
                response = await self.page.context.request.get(
                    url, timeout=timeout_ms
                )
                if response.ok:
                    return await response.body()
            except Exception:
                pass
            try:
                import base64

                encoded = await self.page.evaluate(
                    """async (url) => {
                        const response = await fetch(url, {credentials: 'include'});
                        const buffer = new Uint8Array(await response.arrayBuffer());
                        let binary = '';
                        for (let i = 0; i < buffer.length; i++) {
                            binary += String.fromCharCode(buffer[i]);
                        }
                        return btoa(binary);
                    }""",
                    url,
                )
                return base64.b64decode(encoded) if encoded else None
            except Exception:
                return None

        async def _capture_tiles(self, frame, grid_size: int):
            """Capture les tuiles en pleine résolution depuis les images payload.

            On privilégie toujours les images servies par reCAPTCHA (sprite
            complet + images ``&id=`` des tuiles remplacées). La capture d'écran
            n'est qu'un secours : pendant un remplacement dynamique la tuile est
            en cours de fondu, et une capture à cet instant est délavée.
            """
            srcs = await self._tile_srcs(frame)
            if len(srcs) == grid_size:
                unique_srcs = list(dict.fromkeys(srcs))
                fetched = await asyncio.gather(
                    *(
                        self._fetch_bytes(src_url, timeout_ms=6000)
                        for src_url in unique_srcs
                    ),
                    return_exceptions=True,
                )
                payloads = {
                    src_url: (None if isinstance(body, Exception) else body)
                    for src_url, body in zip(unique_srcs, fetched)
                }
                try:
                    images = _assemble_grid_tiles(payloads, srcs, grid_size)
                except Exception as exc:
                    images = None
                    print(
                        "🧩 [GRID] Assemblage des tuiles impossible "
                        f"({type(exc).__name__}: {exc}) ; fallback capture."
                    )
                if images:
                    aligned = _uniform_tile_images(images)
                    return await self._repair_noisy_tiles(frame, aligned)

            try:
                tiles = frame.locator(".rc-imageselect-tile")
                images = [
                    await tiles.nth(index).screenshot()
                    for index in range(grid_size)
                ]
                return _uniform_tile_images(images)
            except Exception as exc:
                print(
                    "⚠️  [GRID] Capture des tuiles impossible "
                    f"({type(exc).__name__}: {exc})."
                )
                return None

        async def _repair_noisy_tiles(self, frame, images):
            """Remplace les tuiles « neige » par une capture d'écran si propre."""
            levels = _tile_noise_levels(images)
            noisy = [
                index
                for index, level in enumerate(levels)
                if level >= _NOISY_TILE_LAPLACIAN_VAR
            ]
            if not noisy:
                return images
            print(
                "🌫️  [GRID] Tuile(s) bruitée(s) "
                f"{[index + 1 for index in noisy]} → capture d'écran de secours."
            )
            tiles = frame.locator(".rc-imageselect-tile")
            screenshots = list(images)
            replaced = False
            for index in noisy:
                try:
                    screenshots[index] = await tiles.nth(index).screenshot()
                    replaced = True
                except Exception:
                    continue
            if not replaced:
                return images
            return _merge_repaired_tiles(images, screenshots, noisy)

        async def _click_tiles(self, frame, selected: List[int]) -> bool:
            tiles = frame.locator(".rc-imageselect-tile")
            for index in selected:
                try:
                    await tiles.nth(index).click(timeout=4000)
                except Exception as exc:
                    print(
                        f"⚠️  [GRID] Clic sur la tuile {index + 1} impossible "
                        f"({type(exc).__name__}: {exc})."
                    )
                    return False
                if self.click_timeout:
                    await self.page.wait_for_timeout(self.click_timeout)
            return True

        async def _verify_is_skip(self, frame):
            try:
                label = await frame.locator("#recaptcha-verify-button").text_content(
                    timeout=2000
                )
            except Exception:
                label = ""
            return _is_skip_label(label or ""), (label or "").strip()

        async def _reload(self, frame) -> None:
            await self._click_selector(frame, "#recaptcha-reload-button")
            await self.page.wait_for_timeout(1200)

        async def _tiles_loaded(self, frame) -> bool:
            """True si toutes les tuiles de la grille ont fini de charger."""
            try:
                return bool(
                    await frame.evaluate(
                        "() => {"
                        "  const tiles = Array.from(document.querySelectorAll("
                        "    '.rc-imageselect-tile'));"
                        "  const imgs = tiles.map(t => t.querySelector('img'));"
                        "  return tiles.length >= 9"
                        "    && imgs.every(img => img && img.complete"
                        "         && img.naturalWidth > 0)"
                        "    && tiles.every(t =>"
                        "         !t.className.includes('dynamic-selected'));"
                        "}"
                    )
                )
            except Exception:
                return False

        async def _wait_grid_stable(
            self, frame, timeout_ms: int = 15000, stable_ms: int = 600
        ):
            """Attend que la grille soit chargée et stable.

            Crucial pour les défis dynamiques : après un clic ciblé, reCAPTCHA
            remplace la tuile en plusieurs secondes. Analyser pendant le
            remplacement sélectionne des cases incomplètes, puis reCAPTCHA
            répond « Veuillez également vérifier les nouvelles images ».
            """
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_ms / 1000.0
            previous = None
            stable_since = None
            while loop.time() < deadline:
                if await self._tiles_loaded(frame):
                    srcs = tuple(await self._tile_srcs(frame))
                    if srcs and srcs == previous:
                        if (
                            stable_since is not None
                            and (loop.time() - stable_since) * 1000 >= stable_ms
                        ):
                            return srcs
                    else:
                        previous = srcs
                        stable_since = loop.time()
                else:
                    previous = None
                    stable_since = None
                await self.page.wait_for_timeout(250)
            return None

        async def _any_dynamic_selected(self, frame) -> bool:
            """True si une tuile est en cours de remplacement dynamique."""
            try:
                return bool(
                    await frame.evaluate(
                        "() => document.querySelectorAll("
                        "'.rc-imageselect-tile.rc-imageselect-dynamic-selected'"
                        ").length > 0"
                    )
                )
            except Exception:
                return False

        async def _challenge_error(self, frame) -> Optional[str]:
            """Retourne le type d'erreur reCAPTCHA visible dans la bframe.

            reCAPTCHA laisse ces noeuds dans le DOM en permanence : seule leur
            visibilité indique qu'ils sont actifs.
            """
            try:
                visible = await frame.evaluate(
                    "() => Array.from(document.querySelectorAll("
                    "  \"[class*='rc-imageselect-error'],"
                    "   .rc-imageselect-incorrect-response\""
                    ")).filter(node => node.offsetWidth || node.offsetHeight)"
                    "  .map(node => [node.className, (node.innerText || '').trim()])"
                )
            except Exception:
                return None
            if not visible:
                return None
            classes = " ".join(str(item[0]) for item in visible)
            texts = " | ".join(str(item[1]) for item in visible if item[1])
            print(f"🔎 [GRID] Erreur affichée : {classes} :: {texts}")
            if "dynamic-more" in classes:
                return "dynamic-more"
            if "select-more" in classes:
                return "select-more"
            if "select-something" in classes:
                return "select-something"
            if "incorrect-response" in classes:
                return "incorrect"
            return "unknown"

        async def _interpret_verify(self, frame, prompt: str, signature):
            """Interprète la réponse de reCAPTCHA après un clic sur Valider."""
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 7.0
            while loop.time() < deadline:
                await self.page.wait_for_timeout(500)
                token = await self.check_result()
                if token:
                    return token
                error = await self._challenge_error(frame)
                if error:
                    if error in ("dynamic-more", "select-more"):
                        print(
                            f"↩️  [GRID] reCAPTCHA ({error}) : la grille doit "
                            "être réanalysée."
                        )
                        return error
                    print(f"❌ [GRID] reCAPTCHA rejeté ({error}).")
                    return "reload"
                try:
                    current = (prompt, tuple(await self._tile_srcs(frame)))
                except Exception:
                    current = None
                if current is not None and current != signature:
                    await self.page.wait_for_timeout(400)
                    return "next"
            return "reload"

        async def _click_targets_round(
            self,
            frame,
            prompt: str,
            grid_size: int,
            selected_state: dict,
            relaxed: bool,
            veto_active: bool = True,
        ):
            """Clique les cibles détectées qui ne sont pas déjà sélectionnées.

            ``selected_state`` mémorise, pour chaque tuile, l'image sur laquelle
            le clic a eu lieu. Une tuile remplacée par le mode dynamique peut
            donc être cliquée de nouveau si sa nouvelle image correspond.
            """
            await self._wait_grid_stable(frame)
            srcs = tuple(await self._tile_srcs(frame))
            if len(srcs) != grid_size:
                return None
            images = await self._capture_tiles(frame, grid_size)
            if not images or len(images) != grid_size:
                return None
            try:
                response, _ = self.detector.detect(
                    prompt, images, area_captcha=grid_size == 16
                )
            except Exception as exc:
                print(
                    "⚠️  [GRID] Détecteur en échec "
                    f"({type(exc).__name__}: {exc})."
                )
                return None
            if not response:
                raise RuntimeError(
                    "reCognizer n'a reconnu aucun label exploitable pour "
                    f"'{prompt}'."
                )
            selected = _selected_indices(response)
            label = _canonical_challenge_label(prompt)
            clip_scores = None
            if (
                label in self.detector.clip_tile_floors
                or label in self.detector.clip_tile_veto_floors
            ):
                # Une seule passe CLIP pour l'ajout ET le veto.
                clip_scores = self.detector.clip_tile_scores(prompt, images)
            # Rappel complémentaire permanent : CLIP par tuile rattrape les
            # petits objets que YOLO rate sur la grille combinée.
            try:
                clip_selection = set(
                    self.detector.detect_clip_tiles(
                        prompt, images, scores=clip_scores
                    )
                )
                complements = clip_selection - set(selected)
                if complements:
                    print(
                        "🎯 [GRID] CLIP complète YOLO : case(s) "
                        f"{[index + 1 for index in sorted(complements)]}."
                    )
                selected = sorted(set(selected) | clip_selection)
            except Exception:
                pass
            if veto_active and not relaxed:
                # À chaque analyse non relâchée : YOLO fusionne souvent
                # plusieurs scènes et son masque déborde sur les tuiles
                # voisines (pavé, ombre, autre véhicule). CLIP tranche tuile
                # par tuile. Sur un tour dynamique, un remplacement peut être
                # un leurre sans cible : une sélection vide y est donc valide.
                before_veto = set(selected)
                selected = self.detector.veto_clip_tiles(
                    prompt,
                    images,
                    selected,
                    allow_empty=bool(selected_state),
                    scores=clip_scores,
                )
                vetoed_all = bool(before_veto) and not selected
            else:
                vetoed_all = False
            if relaxed:
                # reCAPTCHA a signalé des cibles manquées : seconde passe à
                # seuil abaissé + CLIPSeg, en union avec la détection normale.
                try:
                    extras = self.detector.detect_relaxed(
                        prompt,
                        images,
                        area_captcha=grid_size == 16,
                        scores=clip_scores,
                    )
                    selected = sorted(set(selected) | set(extras))
                except Exception:
                    pass
            _save_challenge_debug(images, prompt, grid_size, selected)
            to_click = [
                index
                for index in selected
                if selected_state.get(index) != srcs[index]
            ]
            if not to_click:
                # -1 = sélection volontairement vidée par le veto (aucune
                # cible parmi les remplacements) : à valider tel quel.
                return -1 if vetoed_all else 0
            print(
                f"🧩 reCognizer : {len(to_click)} case(s) à cliquer sur "
                f"{grid_size} (label: {_canonical_challenge_label(prompt)})."
            )
            if not await self._click_tiles(frame, to_click):
                return None
            for index in to_click:
                selected_state[index] = srcs[index]
            return len(to_click)

        async def _solve_challenge(
            self, frame, prompt: str, grid_size: int, signature
        ):
            """Résout le défi affiché, y compris ses tours dynamiques."""
            selected_state: dict = {}
            clicked_any = False
            relaxed = False
            # ``self.dynamic`` est renseigné par le route handler de reCognizer
            # à partir de la réponse reCAPTCHA. On le complète si reCAPTCHA
            # signale explicitement de nouvelles images.
            dynamic_mode = bool(self.dynamic)

            just_replaced = False
            veto_active = True
            # Vrai si la passe précédente a cliqué au moins une nouvelle image.
            # reCAPTCHA ne réclame « de nouvelles images » que s'il reste une
            # cible : si la réanalyse suivante ne trouve plus rien, insister
            # consommerait tout le budget de challenges pour rien.
            progress_since_more = True
            for _ in range(3):
                dynamic_rounds = 0
                while True:
                    before = tuple(await self._tile_srcs(frame))
                    clicked = await self._click_targets_round(
                        frame,
                        prompt,
                        grid_size,
                        selected_state,
                        relaxed,
                        veto_active,
                    )
                    if clicked is None:
                        return "reload"
                    vetoed_empty = clicked == -1
                    if vetoed_empty:
                        clicked = 0
                    if not clicked:
                        if vetoed_empty:
                            # Le veto a écarté toutes les tuiles : aucune cible
                            # parmi les nouvelles images, on valide tel quel.
                            break
                        if just_replaced and not relaxed:
                            # Les tuiles viennent d'être remplacées : une
                            # seconde analyse plus permissive évite de valider
                            # une grille incomplète (« Veuillez réessayer »).
                            print(
                                "🔎 [GRID] Nouvelles images sans cible "
                                "détectée → seconde analyse (rappel)."
                            )
                            relaxed = True
                            # Une plainte de reCAPTCHA désactive le veto : le
                            # rappel doit pouvoir rétablir une cible écartée.
                            veto_active = False
                            continue
                        break
                    clicked_any = True
                    progress_since_more = True
                    dynamic_rounds += 1
                    if grid_size == 16 or dynamic_rounds > self.max_dynamic_rounds:
                        break
                    if not dynamic_mode:
                        # La classe « dynamic-selected » apparaît dès le clic :
                        # c'est la preuve fiable que la grille se remplace.
                        if await self._any_dynamic_selected(frame):
                            dynamic_mode = True
                    if not dynamic_mode:
                        # Grille statique : pas de remplacement de tuiles.
                        break
                    settled = await self._wait_grid_stable(
                        frame, timeout_ms=15000, stable_ms=700
                    )
                    if settled is None:
                        break
                    just_replaced = tuple(settled) != before
                    if just_replaced:
                        print(
                            "🔁 [GRID] Défi dynamique : nouvelles images → "
                            "réanalyse."
                        )
                    else:
                        # Aucun remplacement : la grille est complète.
                        break

                skip_like, verify_label = await self._verify_is_skip(frame)
                if skip_like:
                    print(
                        f"⏭️  [GRID] Aucune cible sur {grid_size} "
                        f"('{verify_label}') → skip."
                    )
                elif clicked_any:
                    print(
                        f"✅ [GRID] Validation de {grid_size} "
                        f"('{verify_label}')."
                    )
                else:
                    print(
                        f"⚠️  [GRID] Aucune case détectée sur {grid_size} "
                        f"('{verify_label}') → rechargement du CAPTCHA."
                    )
                    return "reload"

                if not await self._click_selector(
                    frame, "#recaptcha-verify-button"
                ):
                    return "reload"
                outcome = await self._interpret_verify(
                    frame, prompt, signature
                )
                if outcome == "dynamic-more":
                    # De nouvelles images sont apparues : on les réanalyse sans
                    # recharger. Pas de détection « relâchée » ici : ce n'est
                    # pas une plainte sur des cibles manquées, et l'élargir
                    # sélectionnait presque toute la grille (8/9 cases). En
                    # revanche on coupe le veto CLIP : il a peut-être écarté
                    # une des nouvelles images attendues.
                    if not progress_since_more:
                        # On a déjà réanalysé sans trouver de cible : les
                        # mêmes images donneront le même résultat. Un CAPTCHA
                        # neuf est plus rapide qu'un enchaînement d'échecs.
                        print(
                            "♻️  [GRID] Nouvelles images sans cible après "
                            "réanalyse → rechargement du CAPTCHA."
                        )
                        return "reload"
                    progress_since_more = False
                    dynamic_mode = True
                    veto_active = False
                    continue
                if outcome == "select-more":
                    if relaxed:
                        return "reload"
                    # Deuxième chance en privilégiant le rappel.
                    relaxed = True
                    veto_active = False
                    continue
                return outcome

            return "reload"

        async def handle_recaptcha(self):
            missing_frame = 0
            for _ in range(self.max_challenges):
                frame = self._find_bframe()
                if frame is None:
                    token = await self.check_result()
                    if token:
                        return token
                    missing_frame += 1
                    if missing_frame >= 5:
                        missing_frame = 0
                        await self.click_checkbox()
                    await self.page.wait_for_timeout(700)
                    continue
                missing_frame = 0

                try:
                    await frame.locator("#rc-imageselect-target").wait_for(
                        state="visible", timeout=15000
                    )
                except Exception:
                    token = await self.check_result()
                    if token:
                        return token
                    await self.page.wait_for_timeout(1000)
                    continue

                prompt = await self._read_prompt(frame)
                if not prompt:
                    await self.page.wait_for_timeout(700)
                    continue
                if not await self._tiles_loaded(frame):
                    await self.page.wait_for_timeout(700)
                    continue

                grid_size = await self._tile_count(frame)
                if grid_size not in VALID_GRID_SIZES:
                    print(
                        f"⚠️  [GRID] Taille de grille invalide ({grid_size}) → "
                        "rechargement du CAPTCHA."
                    )
                    await self._reload(frame)
                    continue

                signature = (prompt, tuple(await self._tile_srcs(frame)))
                print(
                    f"🧩 [GRID] Prompt: '{prompt}' → label: "
                    f"'{_canonical_challenge_label(prompt)}' | DOM: {grid_size} "
                    f"tuile(s) | attendu (catégorie): "
                    f"{_expected_tiles_for_prompt(prompt)}"
                )

                outcome = await self._solve_challenge(
                    frame, prompt, grid_size, signature
                )
                if isinstance(outcome, str) and outcome not in (
                    "reload",
                    "next",
                ):
                    return outcome
                if outcome == "reload":
                    await self._reload(frame)
                await self.page.wait_for_timeout(400)

            raise RuntimeError(
                "reCognizer n'a pas pu résoudre le CAPTCHA après "
                f"{self.max_challenges} challenges."
            )

    challenger = GridChallenger(page, retry_times=8, click_timeout=250)
    challenger.detector = FrenchAwareDetector()
    try:
        token = await asyncio.wait_for(challenger.solve_recaptcha(), timeout=240)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            "reCognizer: délai de 240 s dépassé avant d'obtenir un jeton."
        ) from exc
    if not isinstance(token, str) or not token:
        raise RuntimeError("reCognizer n'a pas retourné de validation reCAPTCHA.")
    return token
