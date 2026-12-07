import re
from thefuzz import fuzz
import logging

logger = logging.getLogger(__name__)

# Prefixes to strip during normalization
PREFIXES = ['mr.', 'mrs.', 'ms.', 'dr.', 'shri', 'smt.', 'smt', 'late', 'late.']

# Suffixes/patterns to keep but normalize
SUFFIX_PATTERNS = {
    r'\s*\(huf\)\s*': ' HUF',
    r'\s*huf\s*\.?\s*$': ' HUF',
    r'\s*\.\s*$': '',
}


def normalize_name(name):
    """Normalize a shareholder name for consistent matching."""
    if not name:
        return ''

    n = name.strip()

    # Uppercase
    n = n.upper()

    # Remove leading/trailing dots and extra spaces
    n = n.strip('. ')

    # Remove common prefixes
    for prefix in PREFIXES:
        if n.lower().startswith(prefix):
            n = n[len(prefix):].strip()

    # Normalize & vs and
    n = re.sub(r'\s*&\s*', ' AND ', n)

    # Normalize HUF variants
    n = re.sub(r'\s*\(\s*HUF\s*\)\s*', ' HUF', n)
    n = re.sub(r'\s+HUF\s*\.?\s*$', ' HUF', n)

    # Remove trailing dots
    n = re.sub(r'\.\s*$', '', n)

    # Collapse multiple spaces
    n = re.sub(r'\s+', ' ', n)

    # Remove leading numbers/serial
    n = re.sub(r'^\d+[\s.)\]]+', '', n)

    return n.strip()


def fuzzy_match_names(name1, name2, threshold=80):
    """Check if two names are likely the same person/entity."""
    n1 = normalize_name(name1)
    n2 = normalize_name(name2)

    if not n1 or not n2:
        return 0

    # Exact match after normalization
    if n1 == n2:
        return 100

    # Token sort ratio handles reordering of words
    score = fuzz.token_sort_ratio(n1, n2)

    return score


def find_best_match(name, name_list, threshold=80):
    """Find the best matching name from a list.
    Returns (best_match, score) or (None, 0) if no match above threshold.
    """
    normalized = normalize_name(name)
    if not normalized:
        return None, 0

    best_match = None
    best_score = 0

    for candidate in name_list:
        candidate_normalized = normalize_name(candidate)
        if not candidate_normalized:
            continue

        # Quick exact match check
        if normalized == candidate_normalized:
            return candidate, 100

        score = fuzz.token_sort_ratio(normalized, candidate_normalized)
        if score > best_score:
            best_score = score
            best_match = candidate

    if best_score >= threshold:
        return best_match, best_score

    return None, best_score


def merge_duplicate_holdings(holdings_list):
    """Merge holdings for the same shareholder name (after normalization).
    Some PDFs list the same person multiple times with different accounts.
    """
    merged = {}
    for h in holdings_list:
        norm = normalize_name(h['name'])
        if norm in merged:
            merged[norm]['shares'] += h['shares']
            if h['percentage'] > 0:
                merged[norm]['percentage'] += h['percentage']
            # Keep the first occurrence's raw name
        else:
            merged[norm] = {
                'name': h['name'],
                'shares': h['shares'],
                'percentage': h['percentage'],
                'category': h.get('category', ''),
                'normalized_name': norm
            }

    return list(merged.values())
