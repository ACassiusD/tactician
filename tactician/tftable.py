"""TFTable public-page acquisition and source-faithful evidence ingestion."""

import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser

import requests

from tactician.ingest import Document, EvidenceUnit, sync_evidence_units, upsert_document


BASE_URL = "https://tftable.cc"
SURFACES = ("meta", "trends", "item-tierlist", "units")
USER_AGENT = "Tactician/0.9 (+https://github.com/ACassiusD/tactician)"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_OBSERVATIONS = 10000
CAVEATS = [
    "TFTable uses custom composition filters and derived algorithms.",
    "Comp overlap and selection bias can affect these observations.",
    "Artifact acquisition timing and game state can bias conditional statistics.",
    "Low play rates require sample-size caution; a filter minimum is not a row sample size.",
    "Missing data does not establish that a composition or item is bad.",
    "Necessity is TFTable's source-specific metric, not a universal item ranking.",
]
SEMANTICS_URLS = [
    BASE_URL + "/blog/introducing-tftable",
    BASE_URL + "/blog/s16-set-review",
]


class SourceFormatError(ValueError):
    """The public source cannot be interpreted without guessing."""


class _NextDataParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.active = False
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self.active = True
            self.blocks.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.blocks[-1] += data


def page_props(html: str, surface: str) -> dict:
    """Read public Next.js hydration JSON, without executing client scripts."""
    if surface not in SURFACES:
        raise SourceFormatError("Unsupported TFTable surface")
    parser = _NextDataParser()
    parser.feed(html)
    if len(parser.blocks) != 1:
        raise SourceFormatError("Expected exactly one TFTable __NEXT_DATA__ payload")
    try:
        def reject_constant(value):
            raise SourceFormatError(f"Non-finite JSON constant: {value}")
        data = json.loads(parser.blocks[0], parse_constant=reject_constant)
        if data["page"] != f"/{surface}":
            raise SourceFormatError("TFTable returned an unexpected page")
        props = data["props"]["pageProps"]
        if not isinstance(props, dict) or not props:
            raise SourceFormatError("TFTable page props are missing")
        return props
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise SourceFormatError("Malformed TFTable page payload") from error


class TFTableClient:
    """Four bounded public-page requests; live use requires source permission."""

    def __init__(self, *, permission_granted: bool = False):
        if not permission_granted:
            raise RuntimeError(
                "TFTable requires permission for automated extraction; "
                "obtain it before enabling live collection"
            )
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html"})
        self.last_request = None
        self.requests_made = 0

    def close(self):
        self.session.close()

    def fetch(self, surface: str) -> dict:
        if surface not in SURFACES or self.requests_made >= len(SURFACES):
            raise ValueError("TFTable collection is limited to four configured pages per run")
        if self.last_request is not None:
            time.sleep(max(0, 2 - (time.monotonic() - self.last_request)))
        self.requests_made += 1
        self.last_request = time.monotonic()
        # Do not follow a redirect to a login, third party, or unexpected endpoint.
        with self.session.get(
            f"{BASE_URL}/{surface}", timeout=(10, 30), stream=True, allow_redirects=False
        ) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise SourceFormatError(f"Unexpected HTTP status {response.status_code}")
            if "text/html" not in response.headers.get("Content-Type", ""):
                raise SourceFormatError("Expected a public HTML page")
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise SourceFormatError("TFTable response exceeded the size limit")
        try:
            html = body.decode("utf-8")
        except UnicodeDecodeError as error:
            raise SourceFormatError("TFTable returned invalid UTF-8") from error
        return page_props(html, surface)


def _object(value, location):
    if not isinstance(value, dict):
        raise SourceFormatError(f"Expected object at {location}")
    return value


def _rows(value, location):
    if not isinstance(value, list):
        raise SourceFormatError(f"Expected list at {location}")
    return [_object(row, location) for row in value]


def _identity(value, location):
    if not isinstance(value, str) or not value.strip():
        raise SourceFormatError(f"Missing identity at {location}")
    return value


def _number(value, location):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SourceFormatError(f"Expected finite numeric metric at {location}")
    return value


def _words(value):
    """Make source IDs searchable without pretending to know localized names."""
    return re.sub(r"([a-z])([A-Z])", r"\1 \2", str(value)).replace("_", " ")


def normalize(surface: str, props: dict, fetched_at: str) -> tuple[Document, list[EvidenceUnit]]:
    """Normalize known public contracts. Reject malformed snapshots before writes."""
    if surface not in SURFACES:
        raise SourceFormatError("Unsupported TFTable surface")
    _object(props, "pageProps")
    records = []
    context = {"locale": props.get("locale"), "patch": None, "set": None}

    def add(keys, name, value, raw, *, source_field, entities=None, extra=None, text_metric=False):
        if value is None or value == "-":
            return  # The raw document retains unavailable fields; no invented zero.
        if text_metric:
            if not isinstance(value, str) or not re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", value):
                raise SourceFormatError(f"Malformed displayed metric {source_field}")
        else:
            _number(value, source_field)
        records.append({
            "keys": [*keys, source_field], "metric_name": name, "metric_value": value,
            "source_field": source_field, "entities": entities or {},
            "context": extra or {}, "raw_record": raw,
        })
        if len(records) > MAX_OBSERVATIONS:
            raise SourceFormatError("TFTable observation limit exceeded; refusing partial snapshot")

    if surface == "meta":
        data = _object(props.get("metaStats"), "metaStats")
        metadata = _object(data.get("metadata"), "metaStats.metadata")
        context.update(metadata)
        for group, name in (("winShare", "Win Share"), ("top4Share", "Top 4 Share")):
            section = _object(data.get(group), group)
            denominator = _number(section.get("sample_size"), group + ".sample_size")
            if denominator <= 0:
                raise SourceFormatError(f"No usable population for {group}")
            for row in _rows(section.get("compositions"), group):
                comp = _identity(row.get("slug"), group + ".slug")
                numerator = _number(row.get("wins"), group + ".wins")
                if numerator < 0 or numerator > denominator:
                    raise SourceFormatError(f"Invalid share numerator for {group}")
                add([group, comp], name, numerator / denominator, row, source_field=group,
                    entities={"comp": comp}, extra={
                        "population_count": denominator, "numerator": numerator,
                        "unit": "fraction", "derivation": "wins / sample_size",
                        "semantics": "Share of all winning boards" if group == "winShare"
                        else "Share of all top-four boards (source also calls the numerator wins)",
                    })
    elif surface == "trends":
        data = _object(props.get("view"), "view")
        context.update({key: value for key, value in data.items() if not isinstance(value, list)})
        context["dateColumns"] = data.get("dateColumns")
        groups = ("compositionRows", "compositionTrendUp", "compositionTrendDown",
                  "winshareTrendUp", "winshareTrendDown")
        for group in groups:
            for row in _rows(data.get(group), group):
                comp = _identity(row.get("slug"), group + ".slug")
                details = {"source_group": group, "source_name": row.get("name")}
                for field, label in (("avgPlacement", "AVP"), ("playRate", "Pick Rate"),
                                     ("winShare", "Win Share"), ("top4Share", "Top 4 Share")):
                    add([group, comp], label, row.get(field), row, source_field=field,
                        entities={"comp": comp}, extra=details, text_metric=True)
                for field in ("avgPlacementDelta", "playRateDelta", "winShareDelta",
                              "top4ShareDelta", "versionDeltaAvg", "versionDeltaPlay"):
                    if row.get(field) is not None:
                        delta = _object(row[field], field)
                        add([group, comp], field, delta.get("value"), row, source_field=field,
                            entities={"comp": comp}, extra={**details, "delta": delta})
    elif surface == "item-tierlist":
        data = _object(props.get("dataset"), "dataset")
        context["source_metadata"] = _object(data.get("metadata"), "dataset.metadata")
        tabs = _object(data.get("tabs"), "dataset.tabs")
        sub_metadata = _object(context["source_metadata"].get("sub_metadata", {}), "sub_metadata")
        for tab, kind in (("artifacts", "Artifact"), ("emblems", "Emblem")):
            section = _object(tabs.get(tab), tab)
            subcontext = _object(sub_metadata.get(tab, {}), "sub_metadata." + tab)
            for row in _rows(section.get("rows"), tab + ".rows"):
                item = _identity(row.get("artifact_id"), tab + ".artifact_id")
                for pair in _rows(row.get("comps"), tab + ".comps"):
                    comp = _identity(pair.get("comp_id"), "comp_id")
                    if "item_strength" not in pair:
                        raise SourceFormatError("Conditional row is missing item_strength")
                    add([tab, item, comp], "item_strength", pair["item_strength"],
                        {"artifact_id": item, **pair}, source_field="item_strength",
                        entities={"comp": comp, "item": item, "item_type": kind,
                                  "unit": pair.get("top_carrier_unit_id")},
                        extra={"source_metadata": subcontext,
                               "semantics": "TFTable Item x Comp relative synergy; signed source value retained. "
                               "The page displays its absolute magnitude. Not unit Necessity.",
                               "display_value": abs(pair["item_strength"]) if isinstance(
                                   pair["item_strength"], (int, float)) else None,
                               "sample_size": pair.get("sample_with"),
                               "top_pair": pair.get("top_pair")})
    else:
        data = _object(props.get("view"), "view")
        context["generatedAt"] = data.get("generatedAt")
        for row in _rows(data.get("priorityMatrixRows"), "priorityMatrixRows"):
            unit = _identity(row.get("unitId"), "unitId")
            for bucket, items in _object(row.get("buckets"), "buckets").items():
                for item in _rows(items, "buckets." + bucket):
                    item_id = _identity(item.get("itemId"), "itemId")
                    if "necessity" not in item:
                        raise SourceFormatError("Unit item record is missing necessity")
                    add([unit, item_id], "Necessity", item["necessity"], item,
                        source_field="necessity", entities={"unit": unit, "item": item_id},
                        extra={"bucket": bucket, "unit_cost": row.get("unitCost"),
                               "core_comp_strengths": row.get("coreCompStrengths"),
                               "semantics": "TFTable's change from the expected unit baseline when this item "
                               "is absent. Source-specific and different from placement delta."})

    if not records:
        raise SourceFormatError("No supported observations; retaining the previous snapshot")
    document = Document(
        source_key=f"tftable:{surface}", source_type="tftable_stats", source_name="TFTable",
        title=f"TFTable {surface} statistical evidence", url=f"{BASE_URL}/{surface}",
        body=json.dumps(props, ensure_ascii=False, sort_keys=True, allow_nan=False),
        fetched_at=fetched_at, patch=context.get("patch"),
        metadata={"surface": surface, "context": context, "caveats": CAVEATS,
                  "semantics_urls": SEMANTICS_URLS, "format": "Next.js pageProps",
                  "snapshot_policy": "latest successful surface; not a historical series"},
    )
    units = {}
    for record in records:
        external_id = "observation:" + hashlib.sha256(
            json.dumps(record["keys"], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if external_id in units:
            raise SourceFormatError("Duplicate statistical identity; refusing ambiguous snapshot")
        entities = record["entities"]
        metadata = {"surface": surface, **entities,
                    "metric_name": record["metric_name"], "metric_value": record["metric_value"],
                    "source_field": record["source_field"], "raw_record": record["raw_record"],
                    "source_context": context, "observation_context": record["context"],
                    "caveats": CAVEATS, "semantics_urls": SEMANTICS_URLS}
        text = "\n".join([
            f"TFTable {surface}: " + "; ".join(f"{k}: {v} ({_words(v)})" for k, v in entities.items() if v),
            f"{record['metric_name']} = {record['metric_value']}",
            "Observation context: " + json.dumps(record["context"], ensure_ascii=False, sort_keys=True),
            "Source context: " + json.dumps(context, ensure_ascii=False, sort_keys=True),
            "Caution: " + " ".join(CAVEATS),
        ])
        units[external_id] = EvidenceUnit(
            document_source_key=document.source_key, external_id=external_id, text=text,
            unit_type="statistic", direct_url=document.url, fetched_at=fetched_at, metadata=metadata,
        )
    # Stable ordering also keeps surrounding context repeatable after source sorting changes.
    return document, [EvidenceUnit(**{**unit.__dict__, "sequence": i})
                      for i, (_, unit) in enumerate(sorted(units.items()))]


def ingest_surface(connection, surface, props, fetched_at):
    document, units = normalize(surface, props, fetched_at)
    connection.execute("SAVEPOINT tftable_surface")
    try:
        changed = int(upsert_document(connection, document))
        changed += sync_evidence_units(connection, document.source_key, units)
        connection.execute("RELEASE SAVEPOINT tftable_surface")
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT tftable_surface")
        connection.execute("RELEASE SAVEPOINT tftable_surface")
        raise
    return {"observations": len(units), "rows_changed": changed}


def collect(connection, fetch, surfaces=SURFACES):
    results = {"surfaces": {}, "errors": []}
    for surface in dict.fromkeys(surfaces):
        try:
            props = fetch(surface)
            fetched_at = datetime.now(timezone.utc).isoformat()
            results["surfaces"][surface] = {
                "status": "success", **ingest_surface(connection, surface, props, fetched_at)
            }
        except (requests.RequestException, SourceFormatError) as error:
            # Never suppress storage failures. Expected source failures retain prior evidence.
            results["surfaces"][surface] = {"status": "failed", "error": str(error)}
            results["errors"].append({"surface": surface, "error": str(error)})
    return results
