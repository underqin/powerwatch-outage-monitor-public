"""Model-selected layout; accepting it never changes or removes source facts."""
import re


def content_key(text):
    # Ignore layout whitespace and source bullet markers, never case, digits,
    # punctuation inside IDs, duplicates, or the order of fields and values.
    text = re.sub(r'^\s*[-*•ꔷ●]\s+', '', str(text), flags=re.M)
    return re.sub(r'\s+', '', text)


def grounded_scope_sections(value, source):
    """Accept arbitrary model-labelled groups only if all source content matches.

    Invalid/missing layout falls back to the complete plain source. Layout is
    optional: failure here must never make an otherwise valid P0 fail.
    """
    if not isinstance(value, list) or not value or not isinstance(source, str) or not source.strip():
        return []
    groups = []
    for group in value:
        if not isinstance(group, dict) or not {'label', 'items'} <= set(group) or set(group) - {'label', 'items', 'style'}:
            return []
        label, items = group['label'], group['items']
        if not isinstance(label, str) or not isinstance(items, list) or not items:
            return []
        # A generated header must be the complete colon-terminated source
        # label. Unlabelled prose is represented by an empty label, preventing
        # a partial word such as 'VM' from becoming a standalone heading.
        if label.strip() and not label.rstrip().endswith((':', '：')):
            return []
        if any(not isinstance(item, str) or not item.strip() for item in items):
            return []
        if 'style' in group and group['style'] not in ('list', 'paragraph'):
            return []
        groups.append({'label': re.sub(r'\s+', ' ', label).strip(),
                       'items': [item.strip() for item in items]})
        if 'style' in group:
            groups[-1]['style'] = group['style']
    projected = '\n'.join(group['label'] + '\n' + '\n'.join(group['items']) for group in groups)
    return groups if content_key(projected) == content_key(source) else []
