import logging
from database import get_session
from modules.shareholder.models import Upload, Holding, Shareholder, Company
from modules.shareholder.parsers.normalizer import normalize_name, fuzzy_match_names
from thefuzz import fuzz

logger = logging.getLogger(__name__)


def compare_uploads(upload_id_1, upload_id_2, top_n=30):
    """Compare holdings between two uploads and return top N changes."""
    session = get_session()
    try:
        # Get holdings for both uploads
        holdings_1 = _get_holdings_dict(session, upload_id_1)
        holdings_2 = _get_holdings_dict(session, upload_id_2)

        # Get upload metadata
        upload_1 = session.query(Upload).get(upload_id_1)
        upload_2 = session.query(Upload).get(upload_id_2)
        company = session.query(Company).get(upload_1.company_id) if upload_1 else None

        all_names = set(list(holdings_1.keys()) + list(holdings_2.keys()))

        # Build fuzzy match mapping from names in upload_2 to upload_1
        match_map = {}  # normalized_name_2 -> normalized_name_1
        unmatched_1 = set(holdings_1.keys())

        for name_2 in holdings_2.keys():
            if name_2 in holdings_1:
                match_map[name_2] = name_2
                unmatched_1.discard(name_2)
            else:
                # Try fuzzy match
                best_match = None
                best_score = 0
                for name_1 in unmatched_1:
                    score = fuzz.token_sort_ratio(name_2, name_1)
                    if score > best_score and score >= 85:
                        best_score = score
                        best_match = name_1

                if best_match:
                    match_map[name_2] = best_match
                    unmatched_1.discard(best_match)

        # Calculate changes
        changes = []

        # Process matched and new entries from upload_2
        processed_from_1 = set()
        for name_2, data_2 in holdings_2.items():
            matched_1_name = match_map.get(name_2)

            if matched_1_name and matched_1_name in holdings_1:
                data_1 = holdings_1[matched_1_name]
                processed_from_1.add(matched_1_name)

                shares_1 = data_1['shares']
                shares_2 = data_2['shares']
                abs_change = shares_2 - shares_1
                pct_change = ((shares_2 - shares_1) / shares_1 * 100) if shares_1 > 0 else 0

                if abs_change > 0:
                    status = 'INCREASED'
                elif abs_change < 0:
                    status = 'DECREASED'
                else:
                    status = 'UNCHANGED'

                changes.append({
                    'name': data_2['raw_name'],
                    'shares_1': shares_1,
                    'shares_2': shares_2,
                    'abs_change': abs_change,
                    'pct_change': round(pct_change, 2),
                    'status': status,
                    'category': data_2.get('category', '')
                })
            else:
                # New entry
                changes.append({
                    'name': data_2['raw_name'],
                    'shares_1': 0,
                    'shares_2': data_2['shares'],
                    'abs_change': data_2['shares'],
                    'pct_change': 100.0,
                    'status': 'NEW',
                    'category': data_2.get('category', '')
                })

        # Process exits (in upload_1 but not in upload_2)
        for name_1, data_1 in holdings_1.items():
            if name_1 not in processed_from_1:
                changes.append({
                    'name': data_1['raw_name'],
                    'shares_1': data_1['shares'],
                    'shares_2': 0,
                    'abs_change': -data_1['shares'],
                    'pct_change': -100.0,
                    'status': 'EXIT',
                    'category': data_1.get('category', '')
                })

        # Sort by absolute percentage change (descending)
        changes.sort(key=lambda x: abs(x['pct_change']), reverse=True)

        # Filter out UNCHANGED for top results
        significant_changes = [c for c in changes if c['status'] != 'UNCHANGED']

        # Summary stats
        total = len(changes)
        new_count = sum(1 for c in changes if c['status'] == 'NEW')
        exit_count = sum(1 for c in changes if c['status'] == 'EXIT')
        increased = sum(1 for c in changes if c['status'] == 'INCREASED')
        decreased = sum(1 for c in changes if c['status'] == 'DECREASED')
        unchanged = sum(1 for c in changes if c['status'] == 'UNCHANGED')

        biggest_gainer = max((c for c in changes if c['pct_change'] > 0 and c['status'] != 'NEW'),
                            key=lambda x: x['pct_change'], default=None)
        biggest_loser = min((c for c in changes if c['pct_change'] < 0 and c['status'] != 'EXIT'),
                           key=lambda x: x['pct_change'], default=None)

        return {
            'company': company.name if company else '',
            'period_1': f"{upload_1.day:02d} {_month_name(upload_1.month)} {upload_1.year}" if upload_1 else '',
            'period_2': f"{upload_2.day:02d} {_month_name(upload_2.month)} {upload_2.year}" if upload_2 else '',
            'top_changes': significant_changes[:top_n],
            'all_changes': changes,
            'summary': {
                'total': total,
                'new': new_count,
                'exits': exit_count,
                'increased': increased,
                'decreased': decreased,
                'unchanged': unchanged,
                'biggest_gainer': biggest_gainer,
                'biggest_loser': biggest_loser
            }
        }
    finally:
        session.close()


def get_chart_data(upload_id_1, upload_id_2, top_n=10):
    """Get data formatted for charts."""
    result = compare_uploads(upload_id_1, upload_id_2, top_n=500)

    # Top gainers (excluding NEW)
    gainers = [c for c in result['all_changes'] if c['status'] == 'INCREASED']
    gainers.sort(key=lambda x: x['pct_change'], reverse=True)
    top_gainers = gainers[:top_n]

    # Top losers (excluding EXIT)
    losers = [c for c in result['all_changes'] if c['status'] == 'DECREASED']
    losers.sort(key=lambda x: x['pct_change'])
    top_losers = losers[:top_n]

    return {
        'top_gainers': top_gainers,
        'top_losers': top_losers,
        'summary': result['summary'],
        'period_1': result['period_1'],
        'period_2': result['period_2']
    }


def get_shareholder_trend(company_id, shareholder_name):
    """Get shareholding trend for a specific shareholder across all uploads."""
    from sqlalchemy import func
    session = get_session()
    try:
        norm_name = normalize_name(shareholder_name)

        uploads = session.query(Upload).filter(
            Upload.company_id == company_id,
            Upload.parsed_status == 'parsed'
        ).order_by(Upload.year, Upload.month).all()

        trend = []
        for upload in uploads:
            total_shares = session.query(func.sum(Holding.num_shares)).join(Shareholder).filter(
                Holding.upload_id == upload.id,
                Shareholder.normalized_name == norm_name
            ).scalar()

            trend.append({
                'period': f"{upload.day:02d} {_month_name(upload.month)} {upload.year}",
                'month': upload.month,
                'year': upload.year,
                'shares': float(total_shares) if total_shares is not None else 0
            })

        return trend
    finally:
        session.close()


def get_distribution_data(upload_id, top_n=20):
    """Get shareholding distribution for pie chart."""
    session = get_session()
    try:
        holdings = session.query(Holding, Shareholder).join(Shareholder).filter(
            Holding.upload_id == upload_id
        ).order_by(Holding.num_shares.desc()).all()

        top_holders = []
        others_shares = 0
        total_shares = sum(h.num_shares for h, s in holdings)

        for i, (holding, shareholder) in enumerate(holdings):
            if i < top_n:
                top_holders.append({
                    'name': shareholder.name,
                    'shares': holding.num_shares,
                    'percentage': round(holding.num_shares / total_shares * 100, 2) if total_shares > 0 else 0
                })
            else:
                others_shares += holding.num_shares

        if others_shares > 0:
            top_holders.append({
                'name': 'Others',
                'shares': others_shares,
                'percentage': round(others_shares / total_shares * 100, 2) if total_shares > 0 else 0
            })

        return top_holders
    finally:
        session.close()


def _get_holdings_dict(session, upload_id):
    """Get holdings for an upload as a dict keyed by normalized name."""
    holdings = session.query(Holding, Shareholder).join(Shareholder).filter(
        Holding.upload_id == upload_id
    ).all()

    result = {}
    for holding, shareholder in holdings:
        norm = shareholder.normalized_name
        if norm in result:
            result[norm]['shares'] += holding.num_shares
        else:
            result[norm] = {
                'shares': holding.num_shares,
                'percentage': holding.percentage,
                'raw_name': holding.raw_name or shareholder.name,
                'category': holding.category or ''
            }
    return result


def _month_name(month_num):
    months = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
              'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    if 1 <= month_num <= 12:
        return months[month_num]
    return str(month_num)


def export_comparison_csv(upload_id_1, upload_id_2):
    """Export comparison results as CSV string."""
    result = compare_uploads(upload_id_1, upload_id_2, top_n=9999)

    lines = ['Rank,Shareholder Name,Shares (Period 1),Shares (Period 2),Absolute Change,% Change,Status']
    for i, change in enumerate(result['all_changes'], 1):
        name = change['name'].replace(',', ' ')
        lines.append(f"{i},{name},{change['shares_1']},{change['shares_2']},"
                      f"{change['abs_change']},{change['pct_change']},{change['status']}")

    return '\n'.join(lines)
