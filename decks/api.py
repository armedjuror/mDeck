import base64
import datetime
import hashlib
import json
import secrets

from django.contrib.auth.views import redirect_to_login
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET

from .models import APIKey, Category, Deck, DeckVersion, OAuthApp, OAuthCode, OAuthToken, Theme, generate_unique_slug


# ── Internal API (CSRF protected, session auth) ───────────────────────────────

@login_required
@require_POST
def deck_new(request):
    data = json.loads(request.body)
    title = data.get('title', 'Untitled Deck').strip() or 'Untitled Deck'
    slug = generate_unique_slug(title)
    deck = Deck.objects.create(
        owner=request.user,
        title=title,
        slug=slug,
        content='## ' + title + '\n\n---\n\n## Slide 2\n\nYour content here.',
    )
    return JsonResponse({'ok': True, 'slug': deck.slug})


@login_required
@require_POST
def deck_save(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    data = json.loads(request.body)

    if 'content' in data:
        deck.content = data['content']
    if 'title' in data and data['title'].strip():
        deck.title = data['title'].strip()
    if 'theme' in data:
        t = Theme.objects.filter(slug=data['theme']).first()
        if t:
            deck.theme = t
    if 'font' in data and data['font'] in dict(Deck.FONT_CHOICES):
        deck.font = data['font']
    if 'font_size' in data:
        try:
            fs = int(data['font_size'])
            if 20 <= fs <= 80:
                deck.font_size = fs
        except (TypeError, ValueError):
            pass
    if 'surface' in data and data['surface'] in ('blank', 'dots', 'rules'):
        deck.surface = data['surface']
    if 'description' in data:
        deck.description = data['description']
    if 'tags' in data:
        deck.tags = data['tags']
    if 'category_id' in data:
        if data['category_id']:
            cat = get_object_or_404(Category, id=data['category_id'], user=request.user)
            deck.category = cat
        else:
            deck.category = None

    deck.save()

    # Create a version snapshot
    DeckVersion.objects.create(deck=deck, content=deck.content)

    return JsonResponse({
        'ok': True,
        'updated_at': deck.updated_at.isoformat(),
        'title': deck.title,
        'slug': deck.slug,
    })


@login_required
@require_POST
def deck_autosave(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    data = json.loads(request.body)
    content = data.get('content', '')
    # Only create a version; don't update the deck itself
    DeckVersion.objects.create(deck=deck, content=content)
    return JsonResponse({'ok': True})


# ── MCP endpoint (Bearer token auth, no CSRF) ─────────────────────────────────

def _mcp_auth(request):
    """Extract and validate Bearer token. Returns User or None."""
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None
    raw_key = auth[7:].strip()

    # Check API key first
    user = APIKey.validate(raw_key)
    if user:
        return user

    # Check OAuth token
    token_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    try:
        token = OAuthToken.objects.select_related('user').get(token_hash=token_hash)
        token.last_used = timezone.now()
        token.save(update_fields=['last_used'])
        return token.user
    except OAuthToken.DoesNotExist:
        return None


@csrf_exempt
def mcp_endpoint(request):
    if request.method == 'GET':
        # Server does not offer SSE — per MCP spec return 405
        return HttpResponse('', status=405)

    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    user = _mcp_auth(request)
    if not user:
        response = JsonResponse({
            'jsonrpc': '2.0',
            'id': None,
            'error': {'code': -32001, 'message': 'Unauthorized'},
        }, status=401)
        # RFC 9728 §5.1: point clients straight at the protected-resource metadata
        response['WWW-Authenticate'] = (
            f'Bearer resource_metadata="{_base_url(request)}/.well-known/oauth-protected-resource"'
        )
        return response

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({
            'jsonrpc': '2.0',
            'id': None,
            'error': {'code': -32700, 'message': 'Parse error'},
        }, status=400)

    rpc_id = body.get('id')
    method = body.get('method', '')
    params = body.get('params') or {}

    # Notifications have no id — acknowledge with 202 per MCP spec
    if rpc_id is None and method.startswith('notifications/'):
        return HttpResponse('', status=202)

    try:
        result = _dispatch_mcp(user, method, params)
    except ToolError as e:
        # Legacy direct-method calls (tools/call returns these as isError results)
        return JsonResponse({
            'jsonrpc': '2.0',
            'id': rpc_id,
            'error': {'code': -32602, 'message': str(e)},
        }, status=200)
    except ValueError as e:
        return JsonResponse({
            'jsonrpc': '2.0',
            'id': rpc_id,
            'error': {'code': -32601, 'message': str(e)},
        }, status=200)
    except Exception:
        return JsonResponse({
            'jsonrpc': '2.0',
            'id': rpc_id,
            'error': {'code': -32603, 'message': 'Internal error'},
        }, status=200)

    return JsonResponse({'jsonrpc': '2.0', 'id': rpc_id, 'result': result})


def _dispatch_mcp(user, method, params):
    # ── MCP protocol methods ──────────────────────────────────────────────────
    if method == 'initialize':
        # Negotiate protocol version — prefer what the client requests if we support it
        _supported = ['2025-03-26', '2024-11-05']
        requested = params.get('protocolVersion', '2024-11-05')
        negotiated = requested if requested in _supported else _supported[0]
        return {
            'protocolVersion': negotiated,
            'capabilities': {'tools': {}, 'prompts': {}},
            'serverInfo': {'name': 'mDeck', 'version': '1.0.0'},
            'instructions': (
                "mDeck is a markdown slide deck tool. Each deck is a markdown document "
                "where slides are separated by a line containing only --- (with blank lines around it).\n\n"
                "SLIDE STRUCTURE:\n"
                "## Slide Title\n"
                "### Optional subtitle\n\n"
                "Content here. Keep each slide focused on one idea.\n\n"
                "---\n\n"
                "## Next Slide\n\n"
                "- Bullet point\n"
                "- **Bold**, *italic*, `inline code`\n\n"
                "MATH (KaTeX):\n"
                "- Inline: $E = mc^2$\n"
                "- Block: $$\\int_0^\\infty e^{-x}\\,dx = 1$$\n\n"
                "CODE BLOCKS:\n"
                "```python\n"
                "def hello():\n"
                "    print('Hello')\n"
                "```\n\n"
                "TOOLS:\n"
                "- create_deck: new deck with title + full markdown content\n"
                "- update_deck: replace a deck's content (use slug)\n"
                "- append_slide: add one slide to end (markdown only, no ---)\n"
                "- get_deck: read full content and metadata\n"
                "- list_decks: see all decks\n\n"
                "PER-SLIDE CONFIG (frontmatter):\n"
                "Optionally start a slide with key: value lines before the ## title:\n\n"
                "---\n"
                "bg: https://example.com/photo.jpg\n"
                "reveal: incremental\n\n"
                "## Slide Title\n"
                "Content here.\n\n"
                "Recognized keys: bg (background image URL), reveal: incremental (list items appear one by one).\n"
                "The config block must be at the very top of the slide, ends at the first blank line.\n"
                "Unknown first lines are treated as content — the block is never mis-detected.\n\n"
                "TIPS: Use ## for every slide title. 5-7 bullet points max per slide. "
                "One concept per slide. Math-heavy slides work best with $$...$$ blocks on their own line."
            ),
        }
    elif method == 'tools/list':
        return {'tools': _mcp_tools_schema()}
    elif method == 'tools/call':
        return _mcp_call_tool(user, params.get('name', ''), params.get('arguments') or {})
    elif method == 'prompts/list':
        return {'prompts': _mcp_prompts_schema()}
    elif method == 'prompts/get':
        return _mcp_get_prompt(params.get('name', ''), params.get('arguments') or {})
    # ── Legacy direct methods (API key clients) ───────────────────────────────
    elif method == 'list_decks':
        return _mcp_list_decks(user)
    elif method == 'get_deck':
        return _mcp_get_deck(user, params)
    elif method == 'create_deck':
        return _mcp_create_deck(user, params)
    elif method == 'update_deck':
        return _mcp_update_deck(user, params)
    elif method == 'append_slide':
        return _mcp_append_slide(user, params)
    elif method == 'list_categories':
        return _mcp_list_categories(user)
    else:
        raise ValueError(f'Unknown method: {method}')


_THEMES = ['dark', 'chalk', 'sepia', 'ocean', 'paper', 'forest']
_SURFACES = ['blank', 'dots', 'rules']

_READ_ONLY = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}


def _mcp_tools_schema():
    return [
        {
            'name': 'list_decks',
            'title': 'List decks',
            'description': (
                "List every deck in the user's mDeck account. Returns id, title, slug, "
                "status (draft / pending / published), theme, tags and updated_at for each. "
                "Use this to find a deck's slug before calling get_deck, update_deck or append_slide."
            ),
            'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
            'annotations': {**_READ_ONLY, 'title': 'List decks'},
        },
        {
            'name': 'get_deck',
            'title': 'Get deck',
            'description': (
                "Read one deck: its full markdown content plus title, theme, category, tags, "
                "status, slide_count and updated_at. Call this before update_deck so you can "
                "edit the current content rather than overwrite it blind."
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'slug': {'type': 'string', 'description': "The deck's slug, as returned by list_decks or create_deck."},
                },
                'required': ['slug'],
                'additionalProperties': False,
            },
            'annotations': {**_READ_ONLY, 'title': 'Get deck'},
        },
        {
            'name': 'create_deck',
            'title': 'Create deck',
            'description': (
                "Create a new deck in the user's account. It is saved as a private draft (never "
                "published) and the call returns its slug, edit_url and present_url. Write the "
                "whole deck in `content`: slides are separated by a line containing only --- "
                "with a blank line on each side, and each slide should start with a ## heading. "
                "Supports KaTeX math ($...$ inline, $$...$$ block), fenced code blocks and tables."
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string', 'description': 'Deck title.'},
                    'content': {
                        'type': 'string',
                        'description': (
                            'Full deck markdown, slides separated by \n\n---\n\n. A slide may start with '
                            'frontmatter lines (bg: <image url>, reveal: incremental) followed by a blank '
                            'line before its ## heading. Defaults to a single title slide.'
                        ),
                    },
                    'theme': {'type': 'string', 'enum': _THEMES, 'description': 'Visual theme. Default: dark.'},
                    'tags': {'type': 'string', 'description': 'Comma-separated tags, e.g. "maths, class 12".'},
                    'category': {
                        'type': 'string',
                        'description': (
                            'Name of one of the user\'s existing categories (case-insensitive; see '
                            'list_categories). Categories are not created by this tool.'
                        ),
                    },
                    'surface': {'type': 'string', 'enum': _SURFACES, 'description': 'Slide background texture. Default: blank.'},
                    'font_size': {'type': 'integer', 'minimum': 20, 'maximum': 80, 'description': 'Base font size in px. Default: 40.'},
                },
                'required': ['title'],
                'additionalProperties': False,
            },
            'annotations': {
                'title': 'Create deck',
                'readOnlyHint': False, 'destructiveHint': False,
                'idempotentHint': False, 'openWorldHint': False,
            },
        },
        {
            'name': 'update_deck',
            'title': 'Update deck',
            'description': (
                "Change an existing deck's content, title, tags or theme. Only the fields you pass "
                "are changed. WARNING: `content` REPLACES THE WHOLE DECK. To edit part of a deck, "
                "call get_deck first, modify that markdown, and send back the complete result. "
                "To add a slide at the end without touching the rest, use append_slide instead. "
                "Each update saves a version snapshot (the last 20 are kept)."
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'slug': {'type': 'string', 'description': "The deck's slug."},
                    'content': {'type': 'string', 'description': 'New full markdown for the entire deck. Replaces all existing slides.'},
                    'title': {'type': 'string', 'description': 'New deck title.'},
                    'tags': {'type': 'string', 'description': 'New comma-separated tags. Replaces the existing tags.'},
                    'theme': {'type': 'string', 'enum': _THEMES, 'description': 'New visual theme.'},
                },
                'required': ['slug'],
                'additionalProperties': False,
            },
            'annotations': {
                'title': 'Update deck',
                'readOnlyHint': False, 'destructiveHint': True,
                'idempotentHint': True, 'openWorldHint': False,
            },
        },
        {
            'name': 'append_slide',
            'title': 'Append slide',
            'description': (
                "Add one slide to the end of an existing deck. Existing slides are left as they are. "
                "Pass the markdown for a single slide (start it with a ## heading) without any --- "
                "separator; the separator is added for you. Returns the new slide_count."
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'slug': {'type': 'string', 'description': "The deck's slug."},
                    'slide_content': {'type': 'string', 'description': 'Markdown for one slide, without ---.'},
                },
                'required': ['slug', 'slide_content'],
                'additionalProperties': False,
            },
            'annotations': {
                'title': 'Append slide',
                'readOnlyHint': False, 'destructiveHint': True,
                'idempotentHint': False, 'openWorldHint': False,
            },
        },
        {
            'name': 'list_categories',
            'title': 'List categories',
            'description': (
                "List the user's deck categories as a tree (root categories with their children), "
                "with each category's name, slug and deck_count. Use a name from here as "
                "create_deck's `category`."
            ),
            'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
            'annotations': {**_READ_ONLY, 'title': 'List categories'},
        },
    ]


_SLIDE_PROMPT_TEMPLATE = """\
You are a slide deck creator. Convert the attached resource (PDF, document, or pasted text) into a structured markdown slide deck. Follow every rule below exactly.

── SLIDE FORMAT ────────────────────────────────────────────────
Slides are separated by a blank line, three dashes, then a blank line:

## Slide Title
Content here.

---

## Next Slide
Content here.

Every slide MUST start with ## Title (h2). Use ### Subtitle for a subtitle on the same slide. Never use --- anywhere inside a slide — it is the slide separator.

── CONTENT RULES ───────────────────────────────────────────────
• STRICTLY based on the resource. Do not add, infer, or hallucinate anything not present in the source.
• One concept per slide. Never mix unrelated ideas.
• Max content per slide: 6–8 bullets OR 1 code block OR 1 equation block OR 1 table. Do not combine multiple heavy elements on one slide.
• Bullet text: max ~10 words per point. Use sub-bullets sparingly (max 2 levels).
• Prose: max 2–3 short sentences per slide. Prefer bullets over paragraphs.
• Total words per slide: aim for under 80 words of visible content.

── FORMATTING ELEMENTS ─────────────────────────────────────────

Bullets & emphasis:
- Plain bullet point
- **Bold** for key terms    *Italic* for emphasis    `code` for names/commands

Code blocks — always include the language tag:
```python
def example():
    return "specify the language"
```

Block quotations — for direct quotes from the source:
> "Exact quote from the resource."
> — Author / Source, p. X

LaTeX math — inline (within a sentence):
The formula $E = mc^2$ shows mass-energy equivalence.

LaTeX math — block (standalone, centered on its own line):
$$
\\nabla \\cdot \\mathbf{E} = \\frac{\\rho}{\\varepsilon_0}
$$

LaTeX rules — CRITICAL, follow exactly:
• Always use _ for subscripts: $A_{31}$ not $A{31}$
• Always use ^ for superscripts: $x^{2}$ not $x{2}$
• Never place ; directly after a closing $. Use a comma or add a space.
• Never chain many $...$ expressions on one line separated by semicolons. Use commas or split across lines.
• Prefer $$ blocks for standalone equations rather than inline $ when the expression is complex.
• When listing multiple math values on one line, use a single $$ block with \\quad separators: $$M_{31}=-12,\\ A_{31}=-12 \\quad M_{32}=-22,\\ A_{32}=22$$

Tables — for comparisons or structured data from the resource:
| Column A | Column B | Column C |
|---|---|---|
| value | value | value |

── SLIDE STRUCTURE ─────────────────────────────────────────────
1. Title slide   — ## [Deck Title]  then  ### Source: [document name]
2. Overview      — 2nd slide: brief outline (4–6 bullets)
3. Content slides — one concept each, strictly from the source
4. Key terms     — define important terms extracted from the resource
5. Summary       — last slide: 3–5 key takeaways, nothing invented

── DO NOT ──────────────────────────────────────────────────────
✗ Invent examples, analogies, or content not in the source
✗ Add opinions, commentary, or external knowledge
✗ Put more than 1 code block or 1 equation block on a single slide
✗ Use --- anywhere except as the slide separator
✗ Wrap the output in a code fence or add any explanation text
✗ Write $A{31}$ — always use _ for subscripts: $A_{31}$
✗ Put ; immediately after a closing $ — use , or a line break instead
✗ Chain multiple $...$ expressions with semicolons on one line — use a single $$...$$ block with \\quad separators

── OUTPUT ──────────────────────────────────────────────────────
Output ONLY the raw markdown. Start directly with the first slide. No preamble, no closing remarks.

── RESOURCE ────────────────────────────────────────────────────
{resource}"""


def _mcp_prompts_schema():
    return [
        {
            'name': 'resource_to_slides',
            'description': 'Convert any resource (PDF, document, or text) into a structured mDeck slide deck in the correct markdown format.',
            'arguments': [
                {
                    'name': 'resource',
                    'description': 'The resource content to convert — paste the text, or describe the topic if attaching a file.',
                    'required': True,
                },
            ],
        }
    ]


def _mcp_get_prompt(name, arguments):
    if name != 'resource_to_slides':
        raise ValueError(f'Unknown prompt: {name}')
    resource = arguments.get('resource', '')
    text = _SLIDE_PROMPT_TEMPLATE.format(resource=resource)
    return {
        'description': 'Convert a resource into an mDeck slide deck.',
        'messages': [
            {
                'role': 'user',
                'content': {'type': 'text', 'text': text},
            }
        ],
    }


class ToolError(ValueError):
    """A problem with the tool call the model can fix (bad slug, bad argument).
    Returned to the client as a tool result with isError=true, per the MCP spec,
    so the model sees the message and can retry."""


def _get_own_deck(user, slug):
    if not slug:
        raise ToolError('slug is required')
    deck = Deck.objects.filter(slug=slug, owner=user).select_related('theme', 'category').first()
    if deck is None:
        raise ToolError(f"Deck '{slug}' not found. Call list_decks to see your decks and their slugs.")
    return deck


def _resolve_theme(slug):
    theme = Theme.objects.filter(slug=slug).first()
    if theme is None:
        valid = ', '.join(Theme.objects.order_by('slug').values_list('slug', flat=True)) or ', '.join(_THEMES)
        raise ToolError(f"Unknown theme '{slug}'. Valid themes: {valid}.")
    return theme


def _resolve_category(user, name):
    category = Category.objects.filter(user=user, name__iexact=name.strip()).first()
    if category is None:
        names = list(Category.objects.filter(user=user).order_by('name').values_list('name', flat=True))
        hint = f"Your categories: {', '.join(names)}." if names else 'You have no categories yet; create one on mdeck.dev first, or omit category.'
        raise ToolError(f"Category '{name}' not found. {hint}")
    return category


def _mcp_call_tool(user, name, args):
    handlers = {
        'list_decks': lambda: _mcp_list_decks(user),
        'get_deck': lambda: _mcp_get_deck(user, args),
        'create_deck': lambda: _mcp_create_deck(user, args),
        'update_deck': lambda: _mcp_update_deck(user, args),
        'append_slide': lambda: _mcp_append_slide(user, args),
        'list_categories': lambda: _mcp_list_categories(user),
    }
    if name not in handlers:
        raise ValueError(f'Unknown tool: {name}')
    try:
        result = handlers[name]()
    except ToolError as e:
        return {'content': [{'type': 'text', 'text': str(e)}], 'isError': True}
    return {'content': [{'type': 'text', 'text': json.dumps(result, indent=2, default=str)}]}


def _mcp_list_decks(user):
    decks = Deck.objects.filter(owner=user).select_related('theme')
    return [
        {
            'id': d.id,
            'title': d.title,
            'slug': d.slug,
            'status': d.status,
            'updated_at': d.updated_at.isoformat(),
            'theme': d.theme.slug if d.theme else 'dark',
            'tags': d.tags,
        }
        for d in decks
    ]


def _mcp_get_deck(user, params):
    deck = _get_own_deck(user, params.get('slug', ''))
    return {
        'title': deck.title,
        'slug': deck.slug,
        'content': deck.content,
        'theme': deck.theme.slug if deck.theme else 'dark',
        'category': deck.category.name if deck.category else None,
        'tags': deck.tags,
        'status': deck.status,
        'slide_count': deck.slide_count(),
        'updated_at': deck.updated_at.isoformat(),
    }


def _mcp_create_deck(user, params):
    title = (params.get('title') or '').strip() or 'Untitled Deck'
    content = params.get('content') or f'## {title}\n\nYour content here.'
    tags = params.get('tags', '')

    theme = _resolve_theme(params['theme']) if params.get('theme') else (
        Theme.objects.filter(slug='dark').first()
    )
    category = _resolve_category(user, params['category']) if params.get('category') else None

    surface = params.get('surface') or 'blank'
    if surface not in _SURFACES:
        raise ToolError(f"Unknown surface '{surface}'. Valid surfaces: {', '.join(_SURFACES)}.")

    font_size = params.get('font_size', 40)
    try:
        font_size = int(font_size)
    except (TypeError, ValueError):
        raise ToolError('font_size must be an integer between 20 and 80.')
    if not 20 <= font_size <= 80:
        raise ToolError(f'font_size {font_size} is out of range; use 20 to 80.')

    slug = generate_unique_slug(title)
    deck = Deck.objects.create(
        owner=user,
        title=title,
        slug=slug,
        content=content,
        theme=theme,
        tags=tags,
        category=category,
        surface=surface,
        font_size=font_size,
    )
    DeckVersion.objects.create(deck=deck, content=content)
    return {
        'slug': deck.slug,
        'edit_url': f'/deck/{deck.slug}/edit/',
        'present_url': f'/deck/{deck.slug}/present/',
    }


def _mcp_update_deck(user, params):
    deck = _get_own_deck(user, params.get('slug', ''))
    # Validate before mutating so a bad theme doesn't half-apply the update.
    theme = _resolve_theme(params['theme']) if params.get('theme') else None
    if 'content' in params and not (params['content'] or '').strip():
        raise ToolError('content is empty. Pass the full deck markdown, or omit content to leave it unchanged.')

    if 'content' in params:
        deck.content = params['content']
    if 'title' in params and params['title'].strip():
        deck.title = params['title'].strip()
    if 'tags' in params:
        deck.tags = params['tags']
    if theme:
        deck.theme = theme
    deck.save()
    DeckVersion.objects.create(deck=deck, content=deck.content)
    return {'updated_at': deck.updated_at.isoformat(), 'slug': deck.slug}


def _mcp_append_slide(user, params):
    slide_content = params.get('slide_content') or ''
    if not slide_content.strip():
        raise ToolError('slide_content is required')
    deck = _get_own_deck(user, params.get('slug', ''))
    deck.content = deck.content.rstrip() + '\n\n---\n\n' + slide_content.strip()
    deck.save()
    DeckVersion.objects.create(deck=deck, content=deck.content)
    return {'updated_at': deck.updated_at.isoformat(), 'slide_count': deck.slide_count()}


def _mcp_list_categories(user):
    cats = Category.objects.filter(user=user).select_related('parent')

    def cat_to_dict(c):
        return {
            'id': c.id,
            'name': c.name,
            'slug': c.slug,
            'parent': c.parent.name if c.parent else None,
            'deck_count': c.deck_count(),
        }

    roots = [c for c in cats if c.parent_id is None]
    result = []
    for root in roots:
        item = cat_to_dict(root)
        item['children'] = [cat_to_dict(c) for c in cats if c.parent_id == root.id]
        result.append(item)
    return result


@require_GET
def mcp_manifest(request):
    host = _base_url(request)
    manifest = {
        'schema_version': 'v1',
        'name': 'mDeck',
        'description': 'Create and manage markdown slide decks. markdown to slides, AI ready.',
        'contact_email': '',
        'auth': {
            'type': 'api_key',
            'instructions': 'Generate an API key from your mDeck profile page (/profile/). Pass it as: Authorization: Bearer <key>',
        },
        'api': {
            'type': 'json-rpc',
            'url': f'{host}/api/mcp/',
        },
        'tools': [
            {
                'name': 'list_decks',
                'description': 'List all your decks',
                'parameters': {},
            },
            {
                'name': 'get_deck',
                'description': 'Get a deck by slug, including full markdown content',
                'parameters': {
                    'slug': {'type': 'string', 'required': True, 'description': 'Deck slug'},
                },
            },
            {
                'name': 'create_deck',
                'description': 'Create a new deck',
                'parameters': {
                    'title': {'type': 'string', 'required': True},
                    'content': {'type': 'string', 'required': False, 'description': 'Markdown content, slides separated by \\n---\\n'},
                    'theme': {'type': 'string', 'required': False, 'enum': ['dark', 'chalk', 'sepia', 'ocean', 'paper', 'forest']},
                    'tags': {'type': 'string', 'required': False, 'description': 'Comma-separated tags'},
                    'category': {'type': 'string', 'required': False, 'description': 'Category name'},
                },
            },
            {
                'name': 'update_deck',
                'description': 'Update an existing deck',
                'parameters': {
                    'slug': {'type': 'string', 'required': True},
                    'content': {'type': 'string', 'required': False},
                    'title': {'type': 'string', 'required': False},
                    'tags': {'type': 'string', 'required': False},
                    'theme': {'type': 'string', 'required': False},
                },
            },
            {
                'name': 'append_slide',
                'description': 'Append a new slide to an existing deck',
                'parameters': {
                    'slug': {'type': 'string', 'required': True},
                    'slide_content': {'type': 'string', 'required': True, 'description': 'Markdown for the new slide (without ---)'},
                },
            },
            {
                'name': 'list_categories',
                'description': 'List all your categories as a nested tree',
                'parameters': {},
            },
        ],
    }
    return JsonResponse(manifest)


# ── OAuth 2.0 (for Claude.ai web and other OAuth clients) ─────────────────────

@csrf_exempt
def oauth_register(request):
    """OAuth 2.0 Dynamic Client Registration (RFC 7591).
    Claude and other MCP clients call this to self-register before the auth flow."""
    if request.method != 'POST':
        return JsonResponse({'error': 'method_not_allowed'}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'invalid_client_metadata'}, status=400)

    client_name = (body.get('client_name') or 'MCP Client')[:100]
    redirect_uris_raw = body.get('redirect_uris', [])
    if not isinstance(redirect_uris_raw, list) or not redirect_uris_raw:
        return JsonResponse({
            'error': 'invalid_client_metadata',
            'error_description': 'redirect_uris is required',
        }, status=400)

    # DCR apps are owned by the first superuser (admin) since no user is
    # logged in at registration time. Authorization is still scoped to
    # the individual user who approves the OAuth flow.
    from django.contrib.auth import get_user_model
    User = get_user_model()
    owner = User.objects.filter(is_superuser=True).first() or User.objects.first()
    if not owner:
        return JsonResponse({'error': 'server_error'}, status=500)

    app, raw_secret = OAuthApp.generate(owner, client_name)
    app.redirect_uris = '\n'.join(str(u) for u in redirect_uris_raw)
    app.save(update_fields=['redirect_uris'])

    return JsonResponse({
        'client_id': app.client_id,
        'client_secret': raw_secret,
        'client_name': client_name,
        'redirect_uris': redirect_uris_raw,
        'grant_types': ['authorization_code'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'client_secret_post',
    }, status=201)

def _base_url(request):
    """Build the base URL with the correct scheme.
    Cloudflare terminates TLS and forwards over HTTP, so request.scheme is
    always 'http' on the origin. CF-Visitor contains the real client scheme."""
    host = request.build_absolute_uri('/').rstrip('/')
    cf_visitor = request.META.get('HTTP_CF_VISITOR', '')
    x_forwarded = request.META.get('HTTP_X_FORWARDED_PROTO', '')
    if '"scheme":"https"' in cf_visitor or x_forwarded == 'https':
        host = 'https://' + host.split('://', 1)[-1]
    return host


@require_GET
def oauth_protected_resource(request):
    """RFC 9728 — lets MCP clients discover the authorization server for this resource."""
    base = _base_url(request)
    return JsonResponse({
        'resource': f'{base}/api/mcp/',
        'authorization_servers': [base],
        'bearer_methods_supported': ['header'],
        'resource_documentation': f'{base}/docs/mcp/',
        'resource_policy_uri': f'{base}/privacy/',
    })


def oauth_metadata(request):
    host = _base_url(request)
    return JsonResponse({
        'issuer': host,
        'authorization_endpoint': f'{host}/oauth/authorize/',
        'token_endpoint': f'{host}/oauth/token/',
        'registration_endpoint': f'{host}/oauth/register/',
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code'],
        'token_endpoint_auth_methods_supported': ['client_secret_post', 'none'],
        'scopes_supported': ['mcp'],
        'code_challenge_methods_supported': ['S256'],
    })


def oauth_authorize(request):
    client_id = request.GET.get('client_id') or request.POST.get('client_id', '')
    redirect_uri = request.GET.get('redirect_uri') or request.POST.get('redirect_uri', '')
    state = request.GET.get('state') or request.POST.get('state', '')
    code_challenge = request.GET.get('code_challenge') or request.POST.get('code_challenge', '')
    code_challenge_method = request.GET.get('code_challenge_method') or request.POST.get('code_challenge_method', '')
    resource = request.GET.get('resource') or request.POST.get('resource', '')

    try:
        app = OAuthApp.objects.select_related('user').get(client_id=client_id)
    except OAuthApp.DoesNotExist:
        return HttpResponse('Unknown client_id', status=400, content_type='text/plain')

    allowed = app.get_redirect_uris()
    if allowed and redirect_uri not in allowed:
        return HttpResponse('redirect_uri not allowed', status=400, content_type='text/plain')

    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())

    if request.method == 'POST':
        action = request.POST.get('action', '')
        sep = '&' if '?' in redirect_uri else '?'

        if action == 'approve':
            code_str = secrets.token_urlsafe(32)
            OAuthCode.objects.create(
                app=app,
                user=request.user,
                code=code_str,
                redirect_uri=redirect_uri,
                expires_at=timezone.now() + datetime.timedelta(minutes=5),
                code_challenge=request.POST.get('code_challenge', ''),
                code_challenge_method=request.POST.get('code_challenge_method', ''),
                resource=request.POST.get('resource', ''),
            )
            url = f'{redirect_uri}{sep}code={code_str}'
            if state:
                url += f'&state={state}'
            return HttpResponseRedirect(url)

        # deny
        url = f'{redirect_uri}{sep}error=access_denied'
        if state:
            url += f'&state={state}'
        return HttpResponseRedirect(url)

    return render(request, 'oauth_authorize.html', {
        'app': app,
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': code_challenge_method,
        'resource': resource,
    })


def _verify_pkce(code_verifier, code_challenge, method):
    """Returns True if code_verifier satisfies the stored code_challenge."""
    if method == 'S256':
        digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
        return computed == code_challenge
    # plain (not recommended but allowed)
    if method == 'plain':
        return code_verifier == code_challenge
    return False


@csrf_exempt
def oauth_token(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'method_not_allowed'}, status=405)

    content_type = request.content_type or ''
    if 'application/json' in content_type:
        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'invalid_request'}, status=400)
        client_id = body.get('client_id', '')
        client_secret = body.get('client_secret', '')
        code = body.get('code', '')
        redirect_uri = body.get('redirect_uri', '')
        code_verifier = body.get('code_verifier', '')
    else:
        client_id = request.POST.get('client_id', '')
        client_secret = request.POST.get('client_secret', '')
        code = request.POST.get('code', '')
        redirect_uri = request.POST.get('redirect_uri', '')
        code_verifier = request.POST.get('code_verifier', '')

    try:
        app = OAuthApp.objects.get(client_id=client_id)
    except OAuthApp.DoesNotExist:
        return JsonResponse({'error': 'invalid_client'}, status=401)

    # Allow public clients (no client_secret) when PKCE is used
    if client_secret and not app.verify_secret(client_secret):
        return JsonResponse({'error': 'invalid_client'}, status=401)

    try:
        auth_code = OAuthCode.objects.select_related('user').get(code=code, app=app, used=False)
    except OAuthCode.DoesNotExist:
        return JsonResponse({'error': 'invalid_grant'}, status=400)

    if auth_code.expires_at < timezone.now():
        return JsonResponse({'error': 'invalid_grant', 'error_description': 'Code expired'}, status=400)

    if auth_code.redirect_uri != redirect_uri:
        return JsonResponse({'error': 'invalid_grant'}, status=400)

    # Validate PKCE if the authorization request included a code_challenge
    if auth_code.code_challenge:
        if not code_verifier:
            return JsonResponse({'error': 'invalid_grant', 'error_description': 'code_verifier required'}, status=400)
        if not _verify_pkce(code_verifier, auth_code.code_challenge, auth_code.code_challenge_method):
            return JsonResponse({'error': 'invalid_grant', 'error_description': 'PKCE verification failed'}, status=400)

    auth_code.used = True
    auth_code.save(update_fields=['used'])

    raw_token = 'mdeck_' + secrets.token_urlsafe(32)
    OAuthToken.objects.create(
        app=app,
        user=auth_code.user,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        resource=auth_code.resource,
    )

    token_response = {
        'access_token': raw_token,
        'token_type': 'Bearer',
        'scope': 'mcp',
        'expires_in': 31536000,  # 1 year; no server-side expiry enforced yet
    }
    if auth_code.resource:
        token_response['resource'] = auth_code.resource

    return JsonResponse(token_response)