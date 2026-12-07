import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db.models import F, Q
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import APIKey, Category, Deck, DeckVersion, OAuthApp, Theme, generate_unique_slug

_FALLBACK_THEME = {'bg': '#0f0f0f', 'text': '#e0e0e0', 'accent': '#4ade80', 'code_bg': '#1a1a1a'}

# Curated font family → Google Fonts URL segment mapping.
# Only fonts in this dict may be loaded — arbitrary fonts are never fetched.
_GF_FAMILIES = {
    'Inter':             'Inter:wght@400;500;600',
    'JetBrains Mono':    'JetBrains+Mono:ital,wght@0,400;0,500;0,600;1,400',
    'Merriweather':      'Merriweather:wght@400;700',
    'Lora':              'Lora:ital,wght@0,400;0,600;1,400',
    'DM Sans':           'DM+Sans:wght@400;500;600',
    'Fraunces':          'Fraunces:ital,wght@0,400;0,600;1,400',
    'Outfit':            'Outfit:wght@400;500;600',
    'Playfair Display':  'Playfair+Display:ital,wght@0,400;0,600;0,700;1,400',
    'Space Grotesk':     'Space+Grotesk:wght@400;500;600',
    'Nunito':            'Nunito:wght@400;500;600',
    'Caveat':            'Caveat:wght@400;600;700',
    'Source Serif 4':    'Source+Serif+4:ital,wght@0,400;0,600;1,400',
    'Raleway':                'Raleway:wght@400;500;600',
    'Josefin Sans':           'Josefin+Sans:wght@400;500;600',
    'Newsreader':             'Newsreader:ital,wght@0,400;0,600;1,400',
    'Bricolage Grotesque':    'Bricolage+Grotesque:wght@400;500;600',
}

_FONT_CSS = {
    'Inter':                 "'Inter', sans-serif",
    'JetBrains Mono':        "'JetBrains Mono', monospace",
    'Merriweather':          "'Merriweather', serif",
    'Lora':                  "'Lora', serif",
    'DM Sans':               "'DM Sans', sans-serif",
    'Fraunces':              "'Fraunces', serif",
    'Outfit':                "'Outfit', sans-serif",
    'Playfair Display':      "'Playfair Display', serif",
    'Space Grotesk':         "'Space Grotesk', sans-serif",
    'Nunito':                "'Nunito', sans-serif",
    'Caveat':                "'Caveat', cursive",
    'Source Serif 4':        "'Source Serif 4', serif",
    'Raleway':               "'Raleway', sans-serif",
    'Josefin Sans':          "'Josefin Sans', sans-serif",
    'Newsreader':            "'Newsreader', serif",
    'Bricolage Grotesque':   "'Bricolage Grotesque', sans-serif",
}


def _resolve_theme(deck):
    """Return the deck's Theme instance, falling back to dark."""
    if deck.theme:
        return deck.theme
    return Theme.objects.filter(slug='dark').first()


def _deck_font_url(deck, theme):
    """Return a Google Fonts URL loading only the fonts this deck needs (present page)."""
    needed = {theme.font_heading, theme.font_body, theme.font_mono, deck.font}
    families = sorted(_GF_FAMILIES[f] for f in needed if f in _GF_FAMILIES)
    if not families:
        return ''
    return 'https://fonts.googleapis.com/css2?' + '&'.join(f'family={f}' for f in families) + '&display=swap'


def _all_theme_fonts_url(themes):
    """Return a Google Fonts URL loading every font used by any theme (editor page)."""
    needed = set()
    for t in themes:
        for fname in [t.font_heading, t.font_body, t.font_mono]:
            if fname in _GF_FAMILIES:
                needed.add(_GF_FAMILIES[fname])
    for fname in [c for c, _ in Deck.FONT_CHOICES]:
        if fname in _GF_FAMILIES:
            needed.add(_GF_FAMILIES[fname])
    families = sorted(needed)
    if not families:
        return ''
    return 'https://fonts.googleapis.com/css2?' + '&'.join(f'family={f}' for f in families) + '&display=swap'


def _theme_font_css(theme):
    """Return the three CSS font-family strings for a theme."""
    return {
        'fontHeadingCss': _FONT_CSS.get(theme.font_heading, "'Inter', sans-serif"),
        'fontBodyCss':    _FONT_CSS.get(theme.font_body,    "'Inter', sans-serif"),
        'fontMonoCss':    _FONT_CSS.get(theme.font_mono,    "'JetBrains Mono', monospace"),
    }


_DARK_FALLBACK = {
    'bg': '#0f0f0f', 'text': '#e0e0e0', 'accent': '#4ade80', 'code_bg': '#1a1a1a',
}


def _theme_config(deck, theme):
    """Return a dict of all theme/deck rendering config for JS injection.
    Falls back to dark-theme values for any field that is empty/None,
    so incomplete theme rows never produce invalid CSS."""
    # Coerce potentially-empty CharField values to reliable strings
    bg      = theme.bg      or _DARK_FALLBACK['bg']
    text    = theme.text    or _DARK_FALLBACK['text']
    accent  = theme.accent  or _DARK_FALLBACK['accent']
    code_bg = theme.code_bg or _DARK_FALLBACK['code_bg']
    return {
        'bg':           bg,
        'text':         text,
        'accent':       accent,
        'codeBg':       code_bg,
        'bgGradient':   theme.bg_gradient   or '',
        'headingColor': theme.heading_color or '',
        'accent2':      theme.accent_2      or '',
        'ruleColor':    theme.rule_color     or '',
        'fontHeadingCss': _FONT_CSS.get(theme.font_heading, "'Inter', sans-serif"),
        'fontBodyCss':    _FONT_CSS.get(theme.font_body,    "'Inter', sans-serif"),
        'fontMonoCss':    _FONT_CSS.get(theme.font_mono,    "'JetBrains Mono', monospace"),
        'fontCss':        deck.font_css_value(),
        'fontSize':       deck.font_size_px(),
        'fontScale':      deck.font_size,
        'surface':        deck.surface,
    }


# ── Index ─────────────────────────────────────────────────────────────────────

def mcp_docs(request):
    return render(request, 'docs_mcp.html', {
        'base_url': 'https://mdeck.dev',
        'contact_email': settings.CONTACT_EMAIL,
    })


def privacy(request):
    return render(request, 'privacy.html', {
        'contact_email': settings.CONTACT_EMAIL,
        'effective_date': settings.PRIVACY_EFFECTIVE_DATE,
    })


def index(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    return render(request, 'landing.html')


# ── Dashboard ──────────────────────────────────────────────────────────────────

@login_required
def dashboard(request):
    # Soft-route first-time users into onboarding. Never a hard block:
    # skip/complete set the flag, and ?skip_onboarding=1 is an escape hatch.
    if not request.user.profile.onboarding_completed and not request.GET.get('skip_onboarding'):
        return redirect('onboarding')

    decks = request.user.decks.all()

    status_filter = request.GET.get('status', '')
    category_slug = request.GET.get('category', '')
    q = request.GET.get('q', '')

    if status_filter:
        decks = decks.filter(status=status_filter)
    if category_slug:
        decks = decks.filter(category__slug=category_slug)

    categories = Category.objects.filter(user=request.user)

    return render(request, 'dashboard.html', {
        'decks': decks,
        'categories': categories,
        'current_status': status_filter,
        'current_category': category_slug,
        'q': q,
    })


# ── Deck detail (owner) ────────────────────────────────────────────────────────

@login_required
def deck_detail(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    Deck.objects.filter(pk=deck.pk).update(view_count=F('view_count') + 1)
    return render(request, 'deck_detail.html', {'deck': deck})


# ── Editor ────────────────────────────────────────────────────────────────────

@login_required
def deck_edit(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    categories = Category.objects.filter(user=request.user)
    themes = Theme.objects.all()
    theme = _resolve_theme(deck)
    themes_list = list(themes)
    return render(request, 'deck_edit.html', {
        'deck': deck,
        'categories': categories,
        'themes': themes_list,
        'font_choices': Deck.FONT_CHOICES,
        'deck_config': _theme_config(deck, theme),
        'theme_font_url': _all_theme_fonts_url(themes_list),
        'themes_font_css': {t.slug: _theme_font_css(t) for t in themes_list},
    })


# ── Slideshow (owner) ─────────────────────────────────────────────────────────

@login_required
def deck_present(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    theme = _resolve_theme(deck)
    return render(request, 'deck_present.html', {
        'deck': deck,
        'theme': theme,
        'back_url': f'/deck/{slug}/',
        'deck_config': _theme_config(deck, theme),
        'theme_font_url': _deck_font_url(deck, theme),
    })


# ── Publish flow (owner) ──────────────────────────────────────────────────────

@login_required
@require_POST
def deck_submit_review(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    if deck.status == 'draft':
        deck.status = 'pending'
        deck.save(update_fields=['status'])
    return JsonResponse({'ok': True, 'status': deck.status})


@login_required
@require_POST
def deck_unpublish(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    deck.status = 'draft'
    deck.save(update_fields=['status'])
    return JsonResponse({'ok': True, 'status': deck.status})


@login_required
@require_POST
def deck_toggle_allow_copy(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    deck.allow_copy = not deck.allow_copy
    deck.save(update_fields=['allow_copy'])
    return JsonResponse({'ok': True, 'allow_copy': deck.allow_copy})


# ── Delete ────────────────────────────────────────────────────────────────────

@login_required
@require_POST
def deck_delete(request, slug):
    deck = get_object_or_404(Deck, slug=slug, owner=request.user)
    deck.delete()
    return JsonResponse({'ok': True})


# ── Categories ────────────────────────────────────────────────────────────────

@login_required
def categories(request):
    cats = Category.objects.filter(user=request.user).select_related('parent')
    # Build tree: roots + children
    roots = [c for c in cats if c.parent_id is None]
    return render(request, 'categories.html', {
        'categories': cats,
        'roots': roots,
    })


@login_required
@require_POST
def category_create(request):
    data = json.loads(request.body)
    name = data.get('name', '').strip()
    parent_id = data.get('parent_id')
    if not name:
        return JsonResponse({'error': 'Name required'}, status=400)
    from django.utils.text import slugify
    slug = slugify(name)
    if not slug:
        return JsonResponse({'error': 'Invalid name'}, status=400)
    # Ensure uniqueness for this user
    base_slug = slug
    counter = 1
    while Category.objects.filter(user=request.user, slug=slug).exists():
        slug = f'{base_slug}-{counter}'
        counter += 1
    parent = None
    if parent_id:
        parent = get_object_or_404(Category, id=parent_id, user=request.user)
    cat = Category.objects.create(user=request.user, name=name, slug=slug, parent=parent)
    return JsonResponse({
        'id': cat.id,
        'name': cat.name,
        'slug': cat.slug,
        'parent_id': cat.parent_id,
    })


@login_required
@require_POST
def category_delete(request, cat_id):
    cat = get_object_or_404(Category, id=cat_id, user=request.user)
    cat.delete()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def category_update(request, cat_id):
    cat = get_object_or_404(Category, id=cat_id, user=request.user)
    data = json.loads(request.body)
    name = data.get('name', '').strip()
    if name:
        cat.name = name
        cat.save(update_fields=['name'])
    return JsonResponse({'ok': True, 'name': cat.name})


# ── Explore ────────────────────────────────────────────────────────────────────

def explore(request):
    decks = Deck.objects.filter(status='published').select_related('owner', 'category').order_by('-updated_at')

    q = request.GET.get('q', '')
    category_slug = request.GET.get('category', '')

    if q:
        decks = decks.filter(Q(title__icontains=q) | Q(tags__icontains=q))
    if category_slug:
        decks = decks.filter(category__slug=category_slug)

    paginator = Paginator(decks, 24)
    page = paginator.get_page(request.GET.get('page', 1))

    # Categories that have at least one published deck
    pub_category_ids = Deck.objects.filter(status='published').exclude(
        category=None
    ).values_list('category_id', flat=True).distinct()
    pub_categories = Category.objects.filter(id__in=pub_category_ids).order_by('name')

    return render(request, 'explore.html', {
        'page': page,
        'q': q,
        'current_category': category_slug,
        'pub_categories': pub_categories,
    })


def _deck_slides_text(deck):
    """Split deck content into slide texts, stripping markdown syntax for SEO."""
    import re
    slides = []
    for raw in deck.content.split('\n---\n'):
        raw = raw.strip()
        if not raw:
            continue
        # Strip math blocks/inline, code fences, and heading markers for plain text
        text = re.sub(r'\$\$[\s\S]*?\$\$', '', raw)
        text = re.sub(r'\$[^$\n]+\$', '', text)
        text = re.sub(r'```[\s\S]*?```', '', text)
        text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)
        text = re.sub(r'[*_`~]', '', text)
        text = re.sub(r'\n{3,}', '\n\n', text).strip()
        slides.append({'raw': raw, 'text': text})
    return slides


def _deck_meta_description(deck, slides):
    if deck.description:
        return deck.description[:160]
    for slide in slides:
        if slide['text']:
            return slide['text'][:160].replace('\n', ' ')
    return f'{deck.title} — a slide deck on mDeck'


def explore_deck(request, slug):
    deck = get_object_or_404(Deck, slug=slug, status='published')
    Deck.objects.filter(pk=deck.pk).update(view_count=F('view_count') + 1)
    slides = _deck_slides_text(deck)
    return render(request, 'deck_detail.html', {
        'deck': deck,
        'public_view': True,
        'seo_slides': slides,
        'meta_description': _deck_meta_description(deck, slides),
    })


def explore_present(request, slug):
    deck = get_object_or_404(Deck, slug=slug, status='published')
    theme = _resolve_theme(deck)
    return render(request, 'deck_present.html', {
        'deck': deck,
        'theme': theme,
        'back_url': f'/explore/{slug}/',
        'deck_config': _theme_config(deck, theme),
        'theme_font_url': _deck_font_url(deck, theme),
    })


@login_required
@require_POST
def deck_copy(request, slug):
    deck = get_object_or_404(Deck, slug=slug, status='published', allow_copy=True)
    new_title = f'Copy of {deck.title}'
    new_slug = generate_unique_slug(new_title)
    owner_name = deck.owner.get_full_name() or deck.owner.email
    new_deck = Deck.objects.create(
        owner=request.user,
        title=new_title,
        slug=new_slug,
        content=deck.content,
        description=f'Copied from "{deck.title}" by {owner_name}.',
        theme=deck.theme,
        status='draft',
    )
    return JsonResponse({'ok': True, 'slug': new_deck.slug})


# ── Profile ────────────────────────────────────────────────────────────────────

@login_required
def profile(request):
    user_profile = request.user.profile
    api_keys = request.user.api_keys.all()
    oauth_apps = request.user.oauth_apps.all()
    return render(request, 'profile.html', {
        'user_profile': user_profile,
        'api_keys': api_keys,
        'oauth_apps': oauth_apps,
    })


@login_required
@require_POST
def profile_update(request):
    data = json.loads(request.body)
    user_profile = request.user.profile
    if 'bio' in data:
        user_profile.bio = data['bio']
    user_profile.save()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def api_key_generate(request):
    data = json.loads(request.body)
    name = data.get('name', 'My API Key').strip() or 'My API Key'
    api_key, raw_key = APIKey.generate(request.user, name)
    return JsonResponse({
        'ok': True,
        'id': api_key.id,
        'name': api_key.name,
        'prefix': api_key.prefix,
        'key': raw_key,  # shown once only
    })


@login_required
@require_POST
def api_key_revoke(request, key_id):
    api_key = get_object_or_404(APIKey, id=key_id, user=request.user)
    api_key.delete()
    return JsonResponse({'ok': True})


@login_required
@require_POST
def oauth_app_create(request):
    data = json.loads(request.body)
    name = data.get('name', 'Claude Web').strip() or 'Claude Web'
    redirect_uris = data.get('redirect_uris', '').strip()
    app, raw_secret = OAuthApp.generate(request.user, name)
    if redirect_uris:
        app.redirect_uris = redirect_uris
        app.save(update_fields=['redirect_uris'])
    return JsonResponse({
        'ok': True,
        'id': app.id,
        'name': app.name,
        'client_id': app.client_id,
        'client_secret': raw_secret,
        'client_secret_prefix': app.client_secret_prefix,
    })


@login_required
@require_POST
def oauth_app_delete(request, app_id):
    app = get_object_or_404(OAuthApp, id=app_id, user=request.user)
    app.delete()
    return JsonResponse({'ok': True})


_SLIDE_TEMPLATE = """\
## Slide Title
### Optional subtitle

Opening line or key idea for this slide.

---

## Bullet Points

- First point
- **Bold text** and *italic text*
- `inline code` for short snippets
- Nested list:
  - Sub-item one
  - Sub-item two

---

## Math Slide

Inline math: $E = mc^2$

Block math (centered, displayed):

$$
\\int_0^\\infty e^{-x}\\,dx = 1
$$

The quadratic formula: $x = \\dfrac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}$

---

## Code Slide

```python
def fibonacci(n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a

print(fibonacci(10))  # 55
```

---

## Image / Quote Slide

> "A quote or callout stands out well on a clean slide."
> — Author Name

---

## Two-Column Style (use a table)

| Left column | Right column |
|---|---|
| Point A | Point B |
| Point C | Point D |

---

## Tips for Great Slides

- One idea per slide
- Short sentences — slides are not essays
- Use `---` (with blank lines above and below) to separate slides
- Math: `$inline$` or `$$block$$`  (KaTeX syntax)
- Code: fenced blocks with a language tag for syntax highlighting
"""


def slide_template_download(request):
    response = HttpResponse(_SLIDE_TEMPLATE, content_type='text/plain; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="slide-template.md"'
    return response


# ── Onboarding ─────────────────────────────────────────────────────────────────

def _onboarding_base_url(request):
    """Base URL with the correct scheme (Cloudflare terminates TLS over HTTP).

    Mirrors api._base_url but without the @require_GET wrapper so it is safe to
    call from POST views.
    """
    host = request.build_absolute_uri('/').rstrip('/')
    cf_visitor = request.META.get('HTTP_CF_VISITOR', '')
    x_forwarded = request.META.get('HTTP_X_FORWARDED_PROTO', '')
    if '"scheme":"https"' in cf_visitor or x_forwarded == 'https':
        host = 'https://' + host.split('://', 1)[-1]
    return host


@login_required
def onboarding(request):
    p = request.user.profile
    return render(request, 'onboarding.html', {
        'onboarding_answers': p.onboarding_answers or {},
        'onboarding_path': p.onboarding_path or '',
        'onboarding_step': p.onboarding_step or 0,
        'skill_md': p.skill_md or '',
        'skill_source': p.skill_source or '',
        'base_url': _onboarding_base_url(request),
    })


@login_required
@require_POST
def onboarding_save(request):
    """Persist partial wizard progress so the flow is resumable."""
    data = json.loads(request.body)
    p = request.user.profile
    if 'answers' in data and isinstance(data['answers'], dict):
        p.onboarding_answers = data['answers']
    if 'path' in data and data['path'] in ('automate', 'no_setup', ''):
        p.onboarding_path = data['path']
    if 'step' in data:
        try:
            p.onboarding_step = max(0, int(data['step']))
        except (TypeError, ValueError):
            pass
    p.save(update_fields=['onboarding_answers', 'onboarding_path', 'onboarding_step'])
    return JsonResponse({'ok': True})


@login_required
@require_POST
def onboarding_generate_skill(request):
    """Blocking: generate the tailored SKILL.md and persist it on the profile."""
    from django.utils import timezone
    from . import skillgen

    data = json.loads(request.body)
    p = request.user.profile
    answers = data.get('answers') if isinstance(data.get('answers'), dict) else p.onboarding_answers
    path = data.get('path') or p.onboarding_path or 'automate'

    skill_md, source = skillgen.generate_skill_md(answers or {}, path, _onboarding_base_url(request))

    p.onboarding_answers = answers or {}
    p.onboarding_path = path if path in ('automate', 'no_setup') else 'automate'
    p.skill_md = skill_md
    p.skill_source = source
    p.skill_generated_at = timezone.now()
    p.save(update_fields=[
        'onboarding_answers', 'onboarding_path',
        'skill_md', 'skill_source', 'skill_generated_at',
    ])
    return JsonResponse({'ok': True, 'skill_md': skill_md, 'source': source})


@login_required
def onboarding_skill_download(request):
    skill_md = request.user.profile.skill_md or ''
    response = HttpResponse(skill_md, content_type='text/markdown; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="SKILL.md"'
    return response


@login_required
@require_POST
def onboarding_complete(request):
    p = request.user.profile
    p.onboarding_completed = True
    p.save(update_fields=['onboarding_completed'])
    return JsonResponse({'ok': True, 'redirect': '/dashboard/'})


@login_required
@require_POST
def onboarding_skip(request):
    p = request.user.profile
    p.onboarding_completed = True
    p.save(update_fields=['onboarding_completed'])
    return JsonResponse({'ok': True, 'redirect': '/dashboard/'})
