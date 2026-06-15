from django.db import migrations, models


def char_to_int(apps, schema_editor):
    Deck = apps.get_model('decks', 'Deck')
    mapping = {'s': 36, 'm': 40, 'l': 46}
    for deck in Deck.objects.all():
        deck.font_size_int = mapping.get(deck.font_size_char, 40)
        deck.save(update_fields=['font_size_int'])


class Migration(migrations.Migration):

    dependencies = [
        ('decks', '0008_enriched_themes_surface_fontscale'),
    ]

    operations = [
        migrations.RenameField(
            model_name='deck',
            old_name='font_size',
            new_name='font_size_char',
        ),
        migrations.AddField(
            model_name='deck',
            name='font_size_int',
            field=models.PositiveSmallIntegerField(default=40),
        ),
        migrations.RunPython(char_to_int, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='deck',
            name='font_size_char',
        ),
        migrations.RenameField(
            model_name='deck',
            old_name='font_size_int',
            new_name='font_size',
        ),
    ]
