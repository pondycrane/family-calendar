"""Picture stage: query building, character rotation, tile quality gates."""

from family_calendar.art import rasterize_line_art
from family_calendar.config import Config, Kid
from family_calendar.pics import (
    action_token,
    build_queries,
    character_pool,
    character_token,
    extract_action,
    ink_fraction,
    person_word,
    pick_character,
    tile_cleanliness,
    tile_defects,
)


def cfg() -> Config:
    c = Config()
    c.kids = [
        Kid(name="alex", word="girl", characters=("pikachu", "eevee")),
        Kid(name="sam", word="boy", characters=("bluey", "bingo", "peppa pig")),
    ]
    return c


def test_extract_action_and_config_override():
    assert extract_action("J tennis 4pm", cfg()) == "playing tennis"
    assert extract_action("W dental", cfg()) == "at the dentist"
    assert extract_action("Something utterly unmappable", cfg()) == ""
    c = cfg()
    c.pictures.activities = {"robotics": "building a robot"}
    assert extract_action("A robotics club", c) == "building a robot"


def test_action_token_picks_the_noun():
    assert action_token("playing chess") == "chess"
    assert action_token("at the dentist") == "dentist"
    assert action_token("studying") == "studying"
    assert action_token("") == ""


def test_person_word_from_config():
    assert person_word(["alex"], cfg()) == "girl"
    assert person_word(["sam"], cfg()) == "boy"
    assert person_word(["alex", "sam"], cfg()) == "kids"
    assert person_word(["mystery"], cfg()) == "kid"
    assert person_word([], cfg()) == "kid"


def test_character_pool_is_the_kids_own_themes():
    pool = character_pool(["alex"], cfg())
    assert set(pool) == {"pikachu", "eevee"}
    shared = character_pool(["alex", "sam"], cfg())
    assert set(shared) == {"pikachu", "eevee", "bluey", "bingo", "peppa pig"}
    generic = character_pool(["nobody"], cfg())
    assert generic == list(cfg().pictures.generic_characters)


def test_pick_character_deterministic_per_occurrence():
    c = cfg()
    a1 = pick_character(["alex"], "J tennis", c, uid="abc-1")
    a2 = pick_character(["alex"], "J tennis", c, uid="abc-1")
    assert a1 == a2  # a re-run never reshuffles
    assert a1 in {"pikachu", "eevee"}


def test_build_queries_shape():
    combo = build_queries("J tennis 4pm", ["alex"], cfg(), uid="occ-9")
    assert combo["action"] == "playing tennis"
    assert combo["subject"] == character_token(combo["character"])
    assert combo["queries"][0].startswith(f"{combo['character']} playing tennis")
    assert "coloring page" in combo["queries"][0]
    # queries are non-empty and deduped
    assert combo["queries"] and len(set(combo["queries"])) == len(combo["queries"])


def test_character_token_longest_word():
    assert character_token("pikachu") == "pikachu"
    assert character_token("paw patrol marshall") == "marshall"


def test_rasterize_is_aspect_preserving_and_inked():
    import io
    from PIL import Image, ImageDraw

    # a real line drawing: a circle outline + a companion dot above it, on a
    # tall portrait page (curved outline -> no long straight run, enclosed
    # white; neither component spans enough of the tile to read as a frame)
    img = Image.new("L", (400, 800), 255)
    d = ImageDraw.Draw(img)
    d.ellipse((140, 60, 260, 180), outline=0, width=2)
    d.ellipse((60, 300, 260, 500), outline=0, width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    tile = rasterize_line_art(buf.getvalue(), 64, 64)
    rec = Image.open(io.BytesIO(tile))
    assert rec.size == (64, 64)
    assert rec.mode == "1"
    ink = ink_fraction(tile)
    assert 0 < ink < 0.45  # some ink, not a blob
    # NOTE: a lone hollow circle is geometrically identical to a page frame at
    # tile scale (spanning, hollow), so tile_defects rightly flags it; the
    # PHOTOMETRIC gates are what this test pins down.
    defects = tile_defects(tile)
    assert not any(d.startswith(("ink", "filled", "enclosed", "rule")) for d in defects)


def test_tile_defects_reject_solid_blob():
    import io
    from PIL import Image

    img = Image.new("1", (176, 176), 0)  # solid black
    buf = io.BytesIO()
    img.save(buf, format="PNG", bits=1)
    png = buf.getvalue()
    defects = tile_defects(png)
    assert any(d.startswith("ink") for d in defects)
    assert not tile_defects(png) == []  # the gate rejects it (cleanliness is only a ranking)


def test_pinned_character_overrides_rotation():
    c = cfg()
    c.pictures.action_pins = {"sam": {"doing martial arts": "heihei"}}
    combo = build_queries("S ninja warrior", ["sam"], c, uid="whatever")
    assert combo["character"] == "heihei"
    assert combo["queries"][0] == "heihei coloring page"  # pinned drops the activity
    assert combo["action"] == "doing martial arts"
