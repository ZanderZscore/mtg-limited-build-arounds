import argparse
import csv
import json
import re
import time
from collections import defaultdict
from itertools import combinations
from pathlib import Path

import requests
import numpy as np
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import PolynomialFeatures, StandardScaler
from sklearn.linear_model import HuberRegressor


CARD_PREFIXES = (
    "opening_hand_",
    "drawn_",
    "tutored_",
)

COLOR_ORDER = "WUBRG"

SCRYFALL_COLLECTION_URL = "https://api.scryfall.com/cards/collection"
SCRYFALL_BATCH_SIZE = 75
SCRYFALL_REQUEST_DELAY_SECONDS = 0.15

SCRYFALL_HEADERS = {
    "User-Agent": "MTGLimitedBuildAroundExplorer/1.0",
    "Accept": "application/json;q=0.9,*/*;q=0.8",
}


def parse_won(value: str) -> int:
    normalized = value.strip().lower()

    if normalized in {"true", "1"}:
        return 1
    if normalized in {"false", "0"}:
        return 0

    raise ValueError(f"Unexpected value in won column: {value!r}")


def normalize_color_context(value: str) -> str | None:
    """
    Canonicalize 17Lands main_colors.

    Examples:
        UW  -> WU
        WU  -> WU
        BUW -> WUB
        G   -> G
    """
    if value is None:
        return None

    text = str(value).strip().upper()
    if not text or any(c not in COLOR_ORDER for c in text):
        return None

    present = {char for char in text if char in COLOR_ORDER}
    if not present:
        return None

    return "".join(
        char for char in COLOR_ORDER
        if char in present
    )


def load_scryfall_cache(cache_path: Path) -> dict[str, str]:
    if not cache_path.exists():
        return {}

    try:
        with cache_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}

    if not isinstance(data, dict):
        return {}

    return {
        str(name): str(type_line)
        for name, type_line in data.items()
    }


def save_scryfall_cache(
    cache_path: Path,
    cache: dict[str, str],
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    with cache_path.open("w", encoding="utf-8") as f:
        json.dump(
            cache,
            f,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )


def batched(items, size):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def normalize_card_name(name: str) -> str:
    """Normalize punctuation for Scryfall without changing CSV card names."""
    name = name.strip().replace("…", "...")
    name = re.sub(r"\s*\.\s*\.\s*\.", "...", name)
    return name.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))


def fetch_card_type_lines(card_names: set[str], cache_path: Path) -> dict[str, str]:
    """Resolve names conservatively; never cache an unvalidated fuzzy match."""
    cache = load_scryfall_cache(cache_path)
    missing = sorted(name for name in card_names if not cache.get(name))
    if not missing:
        return cache
    print(f"Looking up {len(missing)} uncached card types from Scryfall...")

    def key(name):
        name = normalize_card_name(name).casefold()
        return re.sub(r'\s*/+\s*', '//', name)

    def aliases(card):
        names = set()
        for obj in [card, *(card.get('card_faces') or [])]:
            for field in ('name', 'printed_name', 'flavor_name'):
                if obj.get(field):
                    names.add(key(obj[field]))
        return names

    def type_line(card):
        parts = [card.get('type_line') or '']
        parts.extend(face.get('type_line') or '' for face in card.get('card_faces') or [])
        return ' // '.join(dict.fromkeys(p for p in parts if p))

    def accept(name, card):
        if key(name) not in aliases(card) or not type_line(card):
            return False
        cache[name] = type_line(card)
        return True

    # Reuse normalized cache entries only when they agree.
    indexed = defaultdict(set)
    for name, line in cache.items():
        if line:
            indexed[key(name)].add(line)
    for name in missing:
        matches = indexed.get(key(name), set())
        if len(matches) == 1:
            cache[name] = next(iter(matches))

    with requests.Session() as session:
        session.headers.update(SCRYFALL_HEADERS)

        def request(method, url, **kwargs):
            # Conservative pacing for name, collection and search endpoints.
            for attempt in range(4):
                time.sleep(0.55)
                response = session.request(method, url, timeout=30, **kwargs)
                if response.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                    try:
                        delay = float(response.headers.get('Retry-After', 2 ** attempt))
                    except ValueError:
                        delay = 2 ** attempt
                    time.sleep(max(1, delay))
                    continue
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                return response.json()

        # Batch first, then individually recover cards omitted or returned under aliases.
        for number, batch in enumerate(batched([n for n in missing if not cache.get(n)], SCRYFALL_BATCH_SIZE), 1):
            result = request('POST', SCRYFALL_COLLECTION_URL, json={'identifiers': [
                {'name': normalize_card_name(n)} for n in batch]}) or {}
            for name in batch:
                matches = {type_line(c) for c in result.get('data', []) if key(name) in aliases(c) and type_line(c)}
                if len(matches) == 1:
                    cache[name] = next(iter(matches))
            save_scryfall_cache(cache_path, cache)
            print(f'  Scryfall batch {number}: {sum(bool(cache.get(n)) for n in batch)}/{len(batch)} resolved')

        for name in missing:
            if cache.get(name):
                continue
            lookup = normalize_card_name(name)
            # Try exact full name and normalized split-card spacing.
            variants = list(dict.fromkeys([lookup, re.sub(r'\s*/+\s*', ' // ', lookup)]))
            for variant in variants:
                card = request('GET', 'https://api.scryfall.com/cards/named', params={'exact': variant})
                if card and accept(name, card):
                    break
            # Search all printings for alternate printed/flavor names or faces.
            if not cache.get(name):
                query = '!' + json.dumps(lookup, ensure_ascii=False)
                result = request('GET', 'https://api.scryfall.com/cards/search', params={'q': query, 'unique': 'prints', 'include_variations': 'true'})
                candidates = []
                while result:
                    candidates.extend(result.get('data', []))
                    if not result.get('has_more'):
                        break
                    url = result.get('next_page', '')
                    if not url.startswith('https://api.scryfall.com/'):
                        break
                    result = request('GET', url)
                matches = {type_line(c) for c in candidates if key(name) in aliases(c) and type_line(c)}
                if len(matches) == 1:
                    cache[name] = next(iter(matches))
            # Fuzzy is discovery only: require a matching verified alias, not similarity.
            if not cache.get(name):
                card = request('GET', 'https://api.scryfall.com/cards/named', params={'fuzzy': lookup})
                if card and not accept(name, card):
                    print(f"  Rejected unverified fuzzy match: {name!r} -> {card.get('name')!r}")
            if cache.get(name):
                print(f'  Resolved fallback: {name}')
                save_scryfall_cache(cache_path, cache)

    save_scryfall_cache(cache_path, cache)
    unresolved = [n for n in missing if not cache.get(n)]
    if unresolved:
        print('WARNING: Unresolved card types; preprocessing will stop: ' + ', '.join(unresolved))
    return cache


def is_land(type_line: str) -> bool:
    """
    Exclude every card whose Scryfall type line contains Land.
    """
    if not type_line:
        return False

    tokens = (
        type_line.replace("—", " ")
        .replace("-", " ")
        .split()
    )

    return "Land" in tokens


def collect_card_columns(
    header: list[str],
    scryfall_cache_path: Path,
):
    candidate_columns = []
    card_names = set()

    for index, column_name in enumerate(header):
        for prefix in CARD_PREFIXES:
            if column_name.startswith(prefix):
                card_name = column_name[len(prefix):]
                candidate_columns.append((index, card_name))
                card_names.add(card_name)
                break

    type_lines = fetch_card_type_lines(
        card_names,
        scryfall_cache_path,
    )

    unresolved = sorted(name for name in card_names if not type_lines.get(name))
    if unresolved:
        raise ValueError("Unresolved card types; resolve in Scryfall cache before continuing: " + ", ".join(unresolved))

    excluded_lands = {
        card_name
        for card_name in card_names
        if is_land(type_lines.get(card_name, ""))
    }

    print(
        f"Found {len(card_names)} unique cards; "
        f"excluding {len(excluded_lands)} lands."
    )

    return [
        (index, card_name)
        for index, card_name in candidate_columns
        if card_name not in excluded_lands
    ]


def fit_model(rows, contextual=False):
    """Fit unweighted robust quadratic models with grouped out-of-fold predictions."""
    if not rows:
        print("No eligible rows for model.")
        return
    features = []
    targets = []
    groups = []
    for row in rows:
        a, b = sorted((row["card_1_context_win_rate"], row["card_2_context_win_rate"]))
        features.append([a, b, row["color_context_win_rate"]] if contextual else [a, b])
        targets.append(row["context_pair_win_rate"])
        groups.append((row["card_name_1"], row["card_name_2"]))
    x, y = np.asarray(features), np.asarray(targets)
    # Integer group IDs avoid numpy interpreting tuples as a 2D array.
    ids = {g: i for i, g in enumerate(sorted(set(groups)))}
    g = np.array([ids[k] for k in groups])
    if len(ids) < 2:
        print("Fewer than two distinct pairs; no out-of-fold prediction possible.")
        return
    pred = np.full(len(rows), np.nan)
    for train, test in GroupKFold(n_splits=min(5, len(ids))).split(x, y, g):
        model = make_pipeline(PolynomialFeatures(degree=2, include_bias=False),
                              StandardScaler(), HuberRegressor(max_iter=2000))
        model.fit(x[train], y[train])
        pred[test] = np.clip(model.predict(x[test]), 0, 1)
    for row, value in zip(rows, pred):
        row["expected_pair_win_rate"] = float(value)
        row["model_synergy"] = row["context_pair_win_rate"] - float(value)
    residual = y - pred
    print(f"{'Context' if contextual else 'Global'} model: {len(rows):,} observations, "
          f"OOF MAE={np.mean(abs(residual))*100:.2f} pp, RMSE={np.sqrt(np.mean(residual**2))*100:.2f} pp")


def calculate_card_pair_win_rates(
    input_csv: str,
    output_csv: str,
    min_cooccurrences: int = 20,
    scryfall_cache: str | None = None,
):
    """Stream game rows, exclude lands, and fit two robust quadratic models.

    ALL rows pool games; other rows represent individual main_colors contexts.
    Both models use grouped out-of-fold predictions and unweighted pair rows.
    model_synergy is observed minus expected WR, stored as a fraction.
    Diagonal rows retain individual global GIH rates and counts.
    """

    if min_cooccurrences < 1:
        raise ValueError("min_cooccurrences must be at least 1")

    cache_path = (
        Path(scryfall_cache).expanduser().resolve()
        if scryfall_cache
        else (
            Path(__file__).resolve().parent
            / ".scryfall_card_types.json"
        )
    )

    card_stats = defaultdict(lambda: [0, 0])
    pair_stats = defaultdict(lambda: [0, 0])

    context_stats = defaultdict(lambda: [0, 0])
    card_context_stats = defaultdict(lambda: [0, 0])
    pair_context_stats = defaultdict(lambda: [0, 0])

    with open(
        input_csv,
        "r",
        newline="",
        encoding="utf-8",
    ) as f:
        reader = csv.reader(f)
        header = next(reader)

        try:
            won_index = header.index("won")
        except ValueError as exc:
            raise ValueError(
                "Input CSV is missing required column 'won'"
            ) from exc

        try:
            main_colors_index = header.index("main_colors")
        except ValueError as exc:
            raise ValueError(
                "Input CSV is missing required column 'main_colors'."
            ) from exc

        card_columns = collect_card_columns(
            header,
            cache_path,
        )

        for row_number, row in enumerate(reader, start=2):
            if len(row) != len(header):
                raise ValueError(
                    f"Row {row_number} has {len(row)} columns; "
                    f"expected {len(header)}."
                )

            won = parse_won(row[won_index])
            context = normalize_color_context(
                row[main_colors_index]
            )

            if context is not None:
                context_stats[context][0] += 1
                context_stats[context][1] += won

            present_cards = set()

            for column_index, card_name in card_columns:
                value = row[column_index]

                if not value:
                    continue

                try:
                    present = float(value) > 0
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid card count at row {row_number}, "
                        f"column {header[column_index]!r}: {value!r}"
                    ) from exc

                if present:
                    present_cards.add(card_name)

            if not present_cards:
                continue

            for card_name in present_cards:
                stats = card_stats[card_name]
                stats[0] += 1
                stats[1] += won

            sorted_cards = sorted(present_cards)

            for card_1, card_2 in combinations(sorted_cards, 2):
                stats = pair_stats[(card_1, card_2)]
                stats[0] += 1
                stats[1] += won

            if context is None:
                continue

            for card_name in present_cards:
                stats = card_context_stats[(context, card_name)]
                stats[0] += 1
                stats[1] += won

            for card_1, card_2 in combinations(sorted_cards, 2):
                stats = pair_context_stats[
                    (context, card_1, card_2)
                ]
                stats[0] += 1
                stats[1] += won

    # Global rows include ALL eligible pairs, even when no single color
    # context reaches the minimum. Context rows are a separate population.
    global_rows, context_rows = [], []
    def make_row(a, b, context, stats, a_stats, b_stats):
        n, wins = stats
        an, aw = a_stats
        bn, bw = b_stats
        gn, gw = pair_stats[a, b]
        return dict(card_name_1=a, card_name_2=b, win_rate=gw/gn, game_count=gn,
                    color_context=context, context_pair_win_rate=wins/n,
                    context_pair_game_count=n, card_1_context_win_rate=aw/an,
                    card_2_context_win_rate=bw/bn, card_1_context_game_count=an,
                    card_2_context_game_count=bn)
    for (a, b), stats in sorted(pair_stats.items()):
        if stats[0] >= min_cooccurrences:
            global_rows.append(make_row(a, b, "ALL", stats, card_stats[a], card_stats[b]))
    for (c, a, b), stats in sorted(pair_context_stats.items()):
        if stats[0] >= min_cooccurrences:
            row = make_row(a, b, c, stats, card_context_stats[c, a], card_context_stats[c, b])
            cn, cw = context_stats[c]
            row["color_context_win_rate"] = cw/cn
            context_rows.append(row)
    fit_model(global_rows)
    fit_model(context_rows, contextual=True)
    fields = ["card_name_1", "card_name_2", "win_rate", "game_count", "color_context",
              "context_pair_win_rate", "context_pair_game_count", "card_1_context_win_rate",
              "card_1_context_game_count", "card_2_context_win_rate", "card_2_context_game_count",
              "color_context_win_rate", "expected_pair_win_rate", "model_synergy"]
    Path(output_csv).parent.mkdir(parents=True, exist_ok=True)
    with open(output_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for card, (n, wins) in sorted(card_stats.items()):
            if n >= min_cooccurrences:
                writer.writerow(dict(card_name_1=card, card_name_2=card, win_rate=wins/n, game_count=n))
        for row in global_rows + context_rows:
            writer.writerow(row)
            reverse = dict(row, card_name_1=row["card_name_2"], card_name_2=row["card_name_1"])
            for suffix in ("context_win_rate", "context_game_count"):
                reverse[f"card_1_{suffix}"] = row[f"card_2_{suffix}"]
                reverse[f"card_2_{suffix}"] = row[f"card_1_{suffix}"]
            writer.writerow(reverse)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Calculate individual GIH WR and per-main_colors "
            "adjusted pair synergy from 17Lands Game Data."
        )
    )

    parser.add_argument(
        "input_csv",
        help="17Lands Game Data CSV",
    )

    parser.add_argument(
        "output_csv",
        help="Output card-pair CSV",
    )

    parser.add_argument(
        "--min-cooccurrences",
        type=int,
        default=20,
        help=(
            "Minimum games required globally and within each "
            "pair/color context (default: 20)."
        ),
    )

    parser.add_argument(
        "--scryfall-cache",
        default=None,
        help=(
            "Optional path to Scryfall type-line cache. "
            "Default: .scryfall_card_types.json next to script."
        ),
    )

    args = parser.parse_args()

    calculate_card_pair_win_rates(
        input_csv=args.input_csv,
        output_csv=args.output_csv,
        min_cooccurrences=args.min_cooccurrences,
        scryfall_cache=args.scryfall_cache,
    )


if __name__ == "__main__":
    main()
