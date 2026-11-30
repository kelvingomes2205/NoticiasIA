"""Curadoria de notícias de IA via RSS + enriquecimento HTML opcional + Gemini."""

from __future__ import annotations

import html
import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlparse

import requests
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

BRT_TIMEZONE = timezone(timedelta(hours=-3))
ATOM_NS = "{http://www.w3.org/2005/Atom}"

DEFAULT_RSS_FEEDS: list[tuple[str, str]] = [
    (
        "Google News IA (PT-BR)",
        "https://news.google.com/rss/search?q=%22Intelig%C3%AAncia+Artificial%22+when:2d&hl=pt-BR&gl=BR&ceid=BR:pt-419",
    ),
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/technology-lab"),
    (
        "MIT Technology Review AI",
        "https://www.technologyreview.com/topic/artificial-intelligence/feed",
    ),
    ("OpenAI News", "https://openai.com/news/rss.xml"),
]

_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002700-\U000027BF"
    "\U00002600-\U000026FF"
    "\U0000FE00-\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)

_HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NoticiasIA/1.0)"}


@dataclass(frozen=True)
class RawFeedEntry:
    """Representa um item coletado de um feed RSS/Atom e opcionalmente enriquecido."""

    titulo: str
    resumo: str
    fonte: str
    published_utc: datetime
    link: str = ""
    conteudo_pagina: str = ""


class NoticiaEstruturadaLLM(BaseModel):
    """Schema estruturado retornado pelo Gemini para cada notícia."""

    id_unico: str = Field(
        description=(
            "Identificador único em formato slug minúsculo sem espaços "
            "(ex: openai-lanca-novo-modelo-2026-11-24)."
        )
    )
    titulo: str = Field(
        description="Nome claro, natural e chamativo da notícia em português do Brasil."
    )
    fonte: str = Field(description="Nome do veículo, blog oficial ou fonte principal.")
    o_que_aconteceu: str = Field(
        description=(
            "Relato completo e concreto dos fatos (70 a 100 palavras): o que foi anunciado "
            "ou descoberto, números, empresas/modelos envolvidos e contexto factual, sem inventar dados."
        )
    )
    analise_profunda: str = Field(
        description=(
            "Explicação técnica ou estratégica aprofundada (80 a 120 palavras): por que isso "
            "importa, como se compara ao estado atual do mercado, bastidores ou limitações."
        )
    )
    impacto: str = Field(
        description=(
            "Consequências práticas (60 a 90 palavras) para o mercado de IA, desenvolvedores, "
            "empresas ou usuários no curto e médio prazo."
        )
    )


class ListaNoticiasLLM(BaseModel):
    """Lista estruturada das notícias selecionadas pelo Gemini."""

    noticias: list[NoticiaEstruturadaLLM] = Field(
        default_factory=list,
        description="Lista de notícias independentes (1 notícia = 1 item = 1 áudio).",
    )


class NoticiaItem(BaseModel):
    """Notícia pronta para síntese de voz e envio em texto formatado no WhatsApp."""

    id_unico: str
    titulo: str
    fonte: str
    o_que_aconteceu: str
    analise_profunda: str
    impacto: str
    roteiro_falado: str
    texto_whatsapp: str


class _MainTextHTMLParser(HTMLParser):
    """Extrator leve de parágrafos principais usando apenas html.parser da stdlib."""

    _IGNORED_TAGS = frozenset(
        {"script", "style", "noscript", "header", "footer", "nav", "aside", "svg", "form"}
    )
    _MAIN_CONTAINERS = frozenset({"article", "main"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self._main_depth = 0
        self._in_p = False
        self._current_p: list[str] = []
        self._main_paragraphs: list[str] = []
        self._all_paragraphs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return
        if lower in self._MAIN_CONTAINERS:
            self._main_depth += 1
        elif lower == "p":
            self._in_p = True
            self._current_p.clear()

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._IGNORED_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if lower in self._MAIN_CONTAINERS and self._main_depth > 0:
            self._main_depth -= 1
        elif lower == "p" and self._in_p:
            self._in_p = False
            text = re.sub(r"\s+", " ", "".join(self._current_p)).strip()
            self._current_p.clear()
            if len(text) >= 40:
                self._all_paragraphs.append(text)
                if self._main_depth > 0:
                    self._main_paragraphs.append(text)

    def handle_data(self, data: str) -> None:
        if self._ignore_depth == 0 and self._in_p:
            self._current_p.append(data)

    def get_text(self, max_chars: int = 3000) -> str:
        """Retorna texto consolidado priorizando <article>/<main>, limitado a max_chars."""
        paragraphs = self._main_paragraphs if len(self._main_paragraphs) >= 2 else self._all_paragraphs
        joined = " ".join(paragraphs).strip()
        if len(joined) <= max_chars:
            return joined
        return joined[: max_chars - 3].rstrip() + "..."


def _normalize_title_key(text: str) -> str:
    """Normaliza título para deduplicação tolerante a pontuação e acentos."""
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", without_accents)).strip()


def _slugify_id(raw_id: str, fallback_title: str) -> str:
    """Garante um slug seguro em ASCII minúsculo para `id_unico`."""
    source = raw_id.strip() or fallback_title.strip()
    decomposed = unicodedata.normalize("NFKD", source.lower())
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    return slug[:80] if slug else "noticia-sem-id"


def _clean_html_summary(raw_text: str, max_chars: int = 1800) -> str:
    """Remove tags HTML, decodifica entidades e limita tamanho do resumo RSS."""
    unescaped = html.unescape(raw_text or "")
    no_tags = re.sub(r"<[^>]+>", " ", unescaped)
    collapsed = re.sub(r"\s+", " ", no_tags).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def _sanitize_spoken_text(text: str) -> str:
    """Remove links, markdown e emojis mantendo a pontuação natural para TTS."""
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = _EMOJI_PATTERN.sub("", cleaned)
    cleaned = re.sub(r"[*_`#>~]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _ensure_terminal_punctuation(text: str) -> str:
    """Garante pontuação final para pausa natural na síntese de voz."""
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped[-1] in ".!?":
        return stripped
    return stripped + "."


def _build_spoken_script(
    titulo: str,
    fonte: str,
    o_que_aconteceu: str,
    analise_profunda: str,
    impacto: str,
) -> str:
    """Monta o roteiro falado sempre na ordem fixa de 4 partes com transições naturais."""
    title_clean = _sanitize_spoken_text(titulo).rstrip(".:; ")
    source_clean = _sanitize_spoken_text(fonte).rstrip(".:; ") or "fontes do setor"
    what_happened = _ensure_terminal_punctuation(_sanitize_spoken_text(o_que_aconteceu))
    deep_analysis = _ensure_terminal_punctuation(_sanitize_spoken_text(analise_profunda))
    impact_text = _ensure_terminal_punctuation(_sanitize_spoken_text(impacto))

    part_1_intro = f"{title_clean}, segundo apuração de {source_clean}."
    part_2_what = f"O que aconteceu: {what_happened}"
    part_3_analysis = f"Análise profunda: {deep_analysis}"
    part_4_impact = f"Impacto prático: {impact_text}"

    return "\n\n".join([part_1_intro, part_2_what, part_3_analysis, part_4_impact])


def _build_whatsapp_text(
    titulo: str,
    fonte: str,
    o_que_aconteceu: str,
    analise_profunda: str,
    impacto: str,
) -> str:
    """Monta o texto formatado para WhatsApp seguindo a mesma ordem do áudio."""
    title_clean = _sanitize_spoken_text(titulo).rstrip(".:; ")
    source_clean = _sanitize_spoken_text(fonte).rstrip(".:; ") or "Fonte não informada"
    what_happened = _ensure_terminal_punctuation(_sanitize_spoken_text(o_que_aconteceu))
    deep_analysis = _ensure_terminal_punctuation(_sanitize_spoken_text(analise_profunda))
    impact_text = _ensure_terminal_punctuation(_sanitize_spoken_text(impacto))

    return (
        f"*{title_clean}* (_{source_clean}_)\n\n"
        f"*O que aconteceu:* {what_happened}\n\n"
        f"*Análise profunda:* {deep_analysis}\n\n"
        f"*Impacto prático:* {impact_text}"
    )


def _parse_feed_datetime(raw_date: str | None) -> datetime | None:
    """Converte datas RSS (RFC 2822) ou Atom (ISO 8601) para UTC aware."""
    if not raw_date:
        return None
    text = raw_date.strip()
    if not text:
        return None

    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _extract_atom_link(entry: ET.Element) -> str:
    """Extrai o link principal de uma entrada Atom."""
    for link_el in entry.findall(f"{ATOM_NS}link"):
        rel = (link_el.attrib.get("rel") or "alternate").lower()
        href = (link_el.attrib.get("href") or "").strip()
        if href and rel == "alternate":
            return href
    first_link = entry.find(f"{ATOM_NS}link")
    if first_link is not None:
        return (first_link.attrib.get("href") or "").strip()
    return ""


def _extract_entries_from_xml(
    xml_bytes: bytes,
    default_source: str,
) -> list[RawFeedEntry]:
    """Extrai itens de feeds RSS 2.0 ou Atom de forma tolerante."""
    root = ET.fromstring(xml_bytes)
    entries: list[RawFeedEntry] = []

    # RSS 2.0 (<item>)
    for item in root.findall(".//item"):
        title = html.unescape((item.findtext("title") or "")).strip()
        if not title:
            continue

        pub_dt = _parse_feed_datetime(
            item.findtext("pubDate")
            or item.findtext("{http://purl.org/dc/elements/1.1/}date")
        )
        if pub_dt is None:
            continue

        source_el = item.find("source")
        source_name = (
            source_el.text.strip()
            if source_el is not None and source_el.text and source_el.text.strip()
            else default_source
        )
        content_encoded = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
        description = item.findtext("description") or ""
        raw_desc = content_encoded if len(content_encoded) > len(description) else description
        link = (item.findtext("link") or "").strip()

        entries.append(
            RawFeedEntry(
                titulo=title,
                resumo=_clean_html_summary(raw_desc),
                fonte=source_name,
                published_utc=pub_dt,
                link=link,
            )
        )

    if entries:
        return entries

    # Atom (<entry>)
    for entry in root.findall(f".//{ATOM_NS}entry"):
        title = html.unescape((entry.findtext(f"{ATOM_NS}title") or "")).strip()
        if not title:
            continue

        pub_dt = _parse_feed_datetime(
            entry.findtext(f"{ATOM_NS}published") or entry.findtext(f"{ATOM_NS}updated")
        )
        if pub_dt is None:
            continue

        content = entry.findtext(f"{ATOM_NS}content") or ""
        summary = entry.findtext(f"{ATOM_NS}summary") or ""
        raw_desc = content if len(content) > len(summary) else summary

        entries.append(
            RawFeedEntry(
                titulo=title,
                resumo=_clean_html_summary(raw_desc),
                fonte=default_source,
                published_utc=pub_dt,
                link=_extract_atom_link(entry),
            )
        )

    return entries


def _fetch_article_main_text(
    url: str,
    timeout: tuple[float, float] = (2.5, 5.0),
    max_chars: int = 3000,
    max_bytes: int = 524288,
) -> str:
    """Tenta extrair texto principal da página da notícia de forma leve e silenciosa."""
    if not url:
        return ""

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if "news.google.com" in parsed.netloc.lower():
        return ""

    try:
        response = requests.get(
            url,
            headers=_HTTP_HEADERS,
            timeout=timeout,
            stream=True,
        )
        if response.status_code != 200:
            response.close()
            return ""

        content_type = (response.headers.get("Content-Type") or "").lower()
        if content_type and "html" not in content_type and "text" not in content_type:
            response.close()
            return ""

        chunks: list[bytes] = []
        total_read = 0
        for chunk in response.iter_content(chunk_size=16384):
            if not chunk:
                continue
            chunks.append(chunk)
            total_read += len(chunk)
            if total_read >= max_bytes:
                break
        response.close()

        encoding = response.encoding or "utf-8"
        raw_html = b"".join(chunks).decode(encoding, errors="replace")
        parser = _MainTextHTMLParser()
        parser.feed(raw_html)
        parser.close()
        return parser.get_text(max_chars=max_chars)
    except Exception as exc:
        logger.debug("Enriquecimento HTML ignorado para %s: %s", url, exc)
        return ""


class NewsCurator:
    """Coleta notícias recentes via RSS, enriquece contexto e gera briefing em 4 partes."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.6-flash",
        feeds: list[tuple[str, str]] | None = None,
        feed_timeout: tuple[float, float] = (4.0, 8.0),
    ) -> None:
        self.model = model
        self.feeds = feeds or DEFAULT_RSS_FEEDS
        self.feed_timeout = feed_timeout
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=120000,
                retry_options=types.HttpRetryOptions(
                    attempts=3,
                    initial_delay=1.0,
                    max_delay=10.0,
                ),
            ),
        )

    def curate_daily_news(
        self,
        known_titles: list[str] | None = None,
        target_count: int = 5,
    ) -> list[NoticiaItem]:
        """Executa coleta RSS (24h/48h), enriquecimento HTML opcional e curadoria Gemini."""
        recent_titles = (known_titles or [])[-50:]

        candidates = self._collect_recent_rss_entries(
            known_titles=known_titles or [],
            min_required=max(target_count, 3),
        )
        if not candidates:
            logger.warning("Nenhuma notícia recente inédita encontrada nos feeds RSS.")
            return []

        enriched_candidates = self._enrich_candidates_context(candidates)

        try:
            structured = self._structure_news_scripts(
                candidates=enriched_candidates,
                recent_titles=recent_titles,
                target_count=target_count,
            )
        except errors.APIError as exc:
            logger.error("Erro da API Gemini (%s): %s", exc.code, exc.message)
            raise

        valid_items: list[NoticiaItem] = []
        for item in structured.noticias:
            title = _sanitize_spoken_text(item.titulo)
            fonte = _sanitize_spoken_text(item.fonte) or "Fonte não informada"
            o_que = _sanitize_spoken_text(item.o_que_aconteceu)
            analise = _sanitize_spoken_text(item.analise_profunda)
            impacto = _sanitize_spoken_text(item.impacto)

            if not title or not o_que or not analise or not impacto:
                continue

            roteiro_falado = _build_spoken_script(
                titulo=title,
                fonte=fonte,
                o_que_aconteceu=o_que,
                analise_profunda=analise,
                impacto=impacto,
            )
            texto_whatsapp = _build_whatsapp_text(
                titulo=title,
                fonte=fonte,
                o_que_aconteceu=o_que,
                analise_profunda=analise,
                impacto=impacto,
            )
            word_count = len(roteiro_falado.split())
            logger.info("Notícia '%s' montada com %d palavras.", title, word_count)

            valid_items.append(
                NoticiaItem(
                    id_unico=_slugify_id(item.id_unico, title),
                    titulo=title,
                    fonte=fonte,
                    o_que_aconteceu=o_que,
                    analise_profunda=analise,
                    impacto=impacto,
                    roteiro_falado=roteiro_falado,
                    texto_whatsapp=texto_whatsapp,
                )
            )

        logger.info("Curadoria concluída com %d notícia(s) estruturada(s).", len(valid_items))
        return valid_items

    def _collect_recent_rss_entries(
        self,
        known_titles: list[str],
        min_required: int,
        max_total_candidates: int = 24,
    ) -> list[RawFeedEntry]:
        """Etapa 1: Coleta notícias das últimas 24h (com fallback para 48h) nos feeds RSS."""
        logger.info("Etapa 1/2: Coletando notícias recentes em %d feeds RSS...", len(self.feeds))
        known_keys = {_normalize_title_key(t) for t in known_titles if t.strip()}
        all_fetched: list[RawFeedEntry] = []

        with requests.Session() as session:
            session.headers.update(_HTTP_HEADERS)
            for source_name, url in self.feeds:
                try:
                    response = session.get(url, timeout=self.feed_timeout)
                    if response.status_code != 200:
                        logger.warning(
                            "Feed '%s' retornou HTTP %d; seguindo com os demais.",
                            source_name,
                            response.status_code,
                        )
                        continue
                    parsed_entries = _extract_entries_from_xml(
                        xml_bytes=response.content,
                        default_source=source_name,
                    )
                    logger.info("Feed '%s': %d item(ns) lido(s).", source_name, len(parsed_entries))
                    per_source_cap = 8 if "Google News" in source_name else 6
                    parsed_entries.sort(key=lambda e: e.published_utc, reverse=True)
                    all_fetched.extend(parsed_entries[:per_source_cap])
                except (requests.RequestException, ET.ParseError) as exc:
                    logger.warning(
                        "Falha ao ler feed '%s' (%s); seguindo com os demais.",
                        source_name,
                        exc,
                    )

        if not all_fetched:
            return []

        now_utc = datetime.now(timezone.utc)
        for window_hours in (24, 48):
            cutoff = now_utc - timedelta(hours=window_hours)
            seen_keys = set(known_keys)
            selected: list[RawFeedEntry] = []

            for entry in sorted(all_fetched, key=lambda e: e.published_utc, reverse=True):
                if entry.published_utc < cutoff:
                    continue
                title_key = _normalize_title_key(entry.titulo)
                if not title_key or title_key in seen_keys:
                    continue
                seen_keys.add(title_key)
                selected.append(entry)

            if len(selected) >= min_required or window_hours == 48:
                logger.info(
                    "Janela de %dh aplicada: %d notícia(s) inédita(s) selecionada(s) para curadoria.",
                    window_hours,
                    min(len(selected), max_total_candidates),
                )
                return selected[:max_total_candidates]

            logger.info(
                "Apenas %d notícia(s) nas últimas 24h (mínimo %d); ampliando janela para 48h...",
                len(selected),
                min_required,
            )

        return []

    def _enrich_candidates_context(
        self,
        candidates: list[RawFeedEntry],
    ) -> list[RawFeedEntry]:
        """Enriquece candidatos com texto principal da página (timeout curto e 100% opcional)."""
        to_fetch_indices = [
            idx
            for idx, entry in enumerate(candidates)
            if entry.link and len(entry.resumo) < 1500 and "news.google.com" not in entry.link.lower()
        ]
        if not to_fetch_indices:
            return candidates

        logger.info(
            "Enriquecendo contexto de até %d matéria(s) via página original (timeout 5s)...",
            len(to_fetch_indices),
        )
        results = list(candidates)
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = {
                idx: executor.submit(_fetch_article_main_text, candidates[idx].link)
                for idx in to_fetch_indices
            }
            enriched_count = 0
            for idx, future in futures.items():
                try:
                    page_text = future.result(timeout=7.0)
                    if page_text:
                        results[idx] = replace(results[idx], conteudo_pagina=page_text)
                        enriched_count += 1
                except Exception:
                    continue

        logger.info("Contexto adicional extraído com sucesso para %d matéria(s).", enriched_count)
        return results

    def _structure_news_scripts(
        self,
        candidates: list[RawFeedEntry],
        recent_titles: list[str],
        target_count: int,
    ) -> ListaNoticiasLLM:
        """Etapa 2: Seleciona as notícias e gera os 3 blocos analíticos via response_schema."""
        now_brt = datetime.now(BRT_TIMEZONE)
        today_str = now_brt.strftime("%d/%m/%Y")

        excluded_block = (
            "\n".join(f"- {title}" for title in recent_titles)
            if recent_titles
            else "Nenhuma."
        )

        articles_block = "\n\n".join(
            (
                f"[{idx}] Título: {entry.titulo}\n"
                f"Fonte: {entry.fonte}\n"
                f"Publicado em (BRT): {entry.published_utc.astimezone(BRT_TIMEZONE).strftime('%d/%m/%Y %H:%M')}\n"
                f"Resumo RSS: {entry.resumo or 'Sem resumo adicional.'}\n"
                f"Texto da página: {entry.conteudo_pagina or 'Não disponível (use o resumo RSS).'}"
            )
            for idx, entry in enumerate(candidates, start=1)
        )

        desired_max = max(target_count + 1, 5) if target_count > 1 else 2

        structure_prompt = (
            f"Hoje é {today_str} (horário de Brasília). Analise as notícias reais coletadas abaixo "
            "(com resumo RSS e texto principal da página quando disponível) e selecione apenas as mais "
            "relevantes e densas sobre Inteligência Artificial (descartando pautas fora do tema de IA "
            "ou notícias repetidas sobre o mesmo evento).\n\n"
            f"Gere entre {min(target_count, len(candidates))} e {min(desired_max, len(candidates))} itens "
            "no JSON final (1 notícia = 1 item = 1 áudio separado).\n\n"
            "Não inclua notícias equivalentes a estes títulos já enviados anteriormente:\n"
            f"{excluded_block}\n\n"
            "Regras obrigatórias de conteúdo e extensão (meta total de 220 a 340 palavras por notícia):\n"
            "1. `titulo`: nome claro e chamativo em português natural do Brasil.\n"
            "2. `o_que_aconteceu` (70 a 100 palavras): relato completo e concreto dos fatos, números, "
            "empresas/modelos envolvidos e contexto. Atenha-se estritamente aos fatos fornecidos, sem inventar dados.\n"
            "3. `analise_profunda` (80 a 120 palavras): explicação técnica ou estratégica aprofundada sobre "
            "por que isso importa, comparação com o estado atual do mercado, bastidores ou limitações.\n"
            "4. `impacto` (60 a 90 palavras): consequências práticas para o mercado de IA, desenvolvedores, "
            "empresas ou usuários no curto e médio prazo.\n"
            "5. Escreva tudo em português fluido do Brasil pensado para narração em voz alta (sem links, "
            "sem markdown, sem asteriscos, sem hashtags, sem marcadores e sem emojis). "
            "Não repita os rótulos 'O que aconteceu:' dentro dos campos, pois o código fará a montagem final.\n\n"
            "Matérias coletadas:\n\n"
            f"{articles_block}"
        )

        logger.info("Etapa 2/2: Selecionando e estruturando briefings detalhados com Gemini...")
        schema_config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ListaNoticiasLLM,
            temperature=0.35,
            max_output_tokens=12288,
        )
        response = self.client.models.generate_content(
            model=self.model,
            contents=structure_prompt,
            config=schema_config,
        )

        if response.parsed is not None and isinstance(response.parsed, ListaNoticiasLLM):
            return response.parsed

        if response.text:
            return ListaNoticiasLLM.model_validate_json(response.text)

        return ListaNoticiasLLM(noticias=[])
