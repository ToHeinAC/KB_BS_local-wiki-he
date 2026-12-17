"""mentions.py: links set in code where one page's text names another page's title."""

import frontmatter

import mentions
import prompts
import wiki_engine


def _links(**pages: tuple[str, str]) -> dict[str, set[str]]:
    return mentions.links({f"{n}.md": p for n, p in pages.items()})


def test_links_a_page_whose_text_names_another_title():
    got = _links(
        a=("Crop Rotation", "Farmers combine it with green manure each spring."),
        b=("Green Manure", "Plants that are dug in."),
    )
    assert got == {"a.md": {"b.md"}, "b.md": set()}


def test_german_inflection_still_matches():
    got = _links(
        a=("Fruchtfolge", "Sie folgt aus der Nutzung organischer Dünger."),
        b=("Organische Dünger", "Stoffe aus Pflanzen; Regeln einer Fruchtfolge gelten."),
    )
    assert got["a.md"] == {"b.md"}
    assert got["b.md"] == {"a.md"}


def test_a_title_inside_a_longer_word_is_no_mention():
    assert _links(a=("Dünger", "Das Düngergesetz gilt."), b=("Düngergesetz", "x"))["a.md"] == {
        "b.md"
    }
    assert _links(a=("Boden Pflege", "Das Düngergesetz."), b=("Dünger", "x"))["a.md"] == set()


def test_the_longest_title_wins():
    got = _links(
        a=("Overview", "The soil quality index matters."),
        b=("Soil Quality", "x"),
        c=("Soil Quality Index", "y"),
    )
    assert got["a.md"] == {"c.md"}


def test_a_title_inside_an_authority_name_is_no_mention():
    name = "The Department for Trade, Fisheries and Animal Health issued it."
    got = _links(a=("Permit", name), b=("Animal Health", "x"))
    assert got["a.md"] == set()
    german = "Zuständig ist das Landesministerium für Verkehr, Wohnen und ländliche Räume."
    assert _links(a=("Antrag", german), b=("Ländliche Räume", "x"))["a.md"] == set()


def test_an_authority_acting_on_the_topic_is_a_mention():
    got = _links(
        a=("Permit", "The Department for Trade supervises animal health."),
        b=("Animal Health", "x"),
    )
    assert got["a.md"] == {"b.md"}


def test_citations_and_bracketed_sources_are_no_mention():
    body = "Text [Green Manure.md].\n\n## Citations\n- Green Manure\n"
    assert _links(a=("Crop", body), b=("Green Manure", "x"))["a.md"] == set()


def test_short_titles_and_parenthesised_suffixes():
    got = _links(
        a=("Overview", "The rate is set by crop rotation."),
        b=("Rate", "x"),
        c=("Crop Rotation (§ 3)", "y"),
    )
    assert got["a.md"] == {"c.md"}


def test_a_qualified_title_needs_its_qualifier_on_the_page():
    expert = ("Expert Witness (§§ 4–6 FarmAct)", "x")
    assert _links(a=("Trial", "The expert witness is heard."), b=expert)["a.md"] == set()
    named = "Under the FarmAct an expert witness is heard."
    assert _links(a=("Trial", named), b=expert)["a.md"] == {"b.md"}
    assert _links(a=("Trial (FarmAct)", "An expert witness."), b=expert)["a.md"] == {"b.md"}


def test_an_abbreviation_in_parentheses_is_no_qualifier():
    act = ("Farming Act (FaAct)", "x")
    assert _links(a=("Permit", "The Farming Act applies."), b=act)["a.md"] == {"b.md"}


# --- in the wiki: graph and retrieval ---


def _page(wiki_dir, name, title, body="Text.", ptype="concept", related=(), sources=()):
    post = frontmatter.Post(body)
    post.metadata.update(title=title, type=ptype, related=list(related), sources=list(sources))
    (wiki_dir / name).write_text(frontmatter.dumps(post))


def _pairs() -> list[frozenset[str]]:
    edges = wiki_engine.build_typed_graph()["edges"]
    return [frozenset({e["from"], e["to"]}) for e in edges if e["type"] == "related-to"]


def test_graph_draws_mentions_once_and_writes_nothing(wiki_dir):
    _page(wiki_dir, "a.md", "Crop Rotation", "Uses green manure.", related=["b.md"])
    _page(wiki_dir, "b.md", "Green Manure", "Part of crop rotation, see cover crops.")
    _page(wiki_dir, "c.md", "Cover Crops")
    before = (wiki_dir / "b.md").read_text()
    assert sorted(map(sorted, _pairs())) == [["a.md", "b.md"], ["b.md", "c.md"]]
    assert (wiki_dir / "b.md").read_text() == before


def test_graph_has_no_link_to_a_page_it_does_not_draw(wiki_dir):
    _page(wiki_dir, "a.md", "Crop Rotation", related=["summary-doc.md"])
    _page(wiki_dir, "summary-doc.md", "Doc", "On crop rotation.", ptype="source-summary")
    assert wiki_engine.build_typed_graph()["edges"] == []


def test_linked_pages_ranks_mentions_between_links_and_shared_sources(wiki_dir):
    _page(
        wiki_dir, "a.md", "Crop Rotation", "Uses green manure.", related=["z.md"], sources=["d.md"]
    )
    _page(wiki_dir, "b.md", "Sibling Page", sources=["d.md"])
    _page(wiki_dir, "m.md", "Green Manure")
    _page(wiki_dir, "n.md", "Yield", "Depends on crop rotation.")
    _page(wiki_dir, "z.md", "Linked Page")
    got = [(p["filename"], p["kind"]) for p in wiki_engine.linked_pages(["a.md"])]
    assert got == [
        ("z.md", "link"),
        ("m.md", "mention"),
        ("n.md", "mention"),
        ("b.md", "shared-source"),
    ]


# --- links the model writes to pages of the same ingest ---


def _block(name, title, related=(), ptype="concept"):
    rel = ", ".join(f'"{r}"' for r in related)
    return (
        f'=== {name} ===\n---\ntitle: "{title}"\ntype: {ptype}\nsources: []\nrelated: [{rel}]\n'
        f"---\n\n## Key facts\n- {title}\n\n{title} text.\n\n=== END ===\n"
    )


def _ingest(monkeypatch, *responses):
    replies = iter(responses)
    monkeypatch.setattr(wiki_engine.ollama_client, "generate", lambda *_a, **_k: next(replies))
    monkeypatch.setattr(wiki_engine, "_route_cross_language", lambda *_a: None)
    monkeypatch.setenv("INGEST_QA", "0")
    monkeypatch.setenv("INGEST_DESCRIPTION", "0")
    ctx = wiki_engine.ingest_begin("Text.", "doc.md")
    for i in range(len(responses)):
        wiki_engine.ingest_piece(ctx, "Text.", i, len(responses))
    return ctx


def _related(wiki_dir, name):
    return frontmatter.load(str(wiki_dir / name)).metadata["related"]


def test_link_to_a_later_page_of_the_response_is_kept(wiki_dir, monkeypatch):
    _ingest(
        monkeypatch,
        _block("tide.md", "Tide Tables", ["harbour.md", "nowhere.md"])
        + _block("harbour.md", "Harbour Depth", ["tide.md"]),
    )
    assert _related(wiki_dir, "tide.md") == ["harbour.md"]
    assert _related(wiki_dir, "harbour.md") == ["tide.md"]


def test_link_to_a_page_of_a_later_piece_is_kept(wiki_dir, monkeypatch):
    _ingest(
        monkeypatch,
        _block("tide.md", "Tide Tables", ["harbour.md"]),
        _block("harbour.md", "Harbour Depth"),
    )
    assert _related(wiki_dir, "tide.md") == ["harbour.md"]


def test_link_follows_a_page_that_code_filed_under_another_name(wiki_dir, monkeypatch):
    _page(wiki_dir, "harbour-depth.md", "Harbour Depth")
    _ingest(
        monkeypatch,
        _block("summary-x.md", "Doc", ["depth.md"], "source-summary")
        + _block("tide.md", "Tide Tables", ["depth.md", "summary-x.md"])
        + _block("depth.md", "Harbour Depth", ["depth.md"]),
    )
    assert not (wiki_dir / "depth.md").exists()
    assert _related(wiki_dir, "tide.md") == ["harbour-depth.md", "summary-doc.md"]
    assert _related(wiki_dir, "summary-doc.md") == ["harbour-depth.md"]
    assert _related(wiki_dir, "harbour-depth.md") == []  # never a link to itself


def test_the_link_rule_names_what_to_link_and_excludes_summaries():
    rule = prompts.INGEST_PROMPT.split("\n4. ")[1].split("\n5. ")[0]
    assert "before or after" in rule
    assert "Never list a summary-" in rule
    assert "When in doubt, use an empty list" not in rule
