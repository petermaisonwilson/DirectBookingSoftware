"""Approved portable font stacks shared by screens, documents and mail."""
DEFAULT_FONT = 'Arial'
FONT_STACKS = {
    'Arial': 'Arial, Helvetica, sans-serif',
    'Calibri': 'Calibri, Arial, sans-serif',
    'Segoe UI': "'Segoe UI', Arial, sans-serif",
    'Tahoma': 'Tahoma, Arial, sans-serif',
    'Verdana': 'Verdana, Geneva, sans-serif',
    'Trebuchet MS': "'Trebuchet MS', Arial, sans-serif",
    'Georgia': 'Georgia, Times, serif',
    'Times New Roman': "'Times New Roman', Times, serif",
}


def font_stack(value):
    return FONT_STACKS.get(value, FONT_STACKS[DEFAULT_FONT])


def preference(context, key):
    if context is not None and key in context.keys() and context[key] in FONT_STACKS:
        return context[key]
    return DEFAULT_FONT
