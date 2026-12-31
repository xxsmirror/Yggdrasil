"""Offline unit tests for the lightweight HTML -> Markdown capability."""

from __future__ import annotations

from pathlib import Path

from yggdrasil.capabilities import count_words, html_to_markdown

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_headings_paragraphs_and_blank_line_compaction() -> None:
    html = """
    <html><body>
      <h1>Main Title</h1>
      <p>First paragraph.</p>
      <p>Second paragraph with <strong>bold</strong> and <code>code</code>.</p>
      <h2>Section</h2>
      <h3>Sub-section</h3>
      <h4>H4</h4><h5>H5</h5><h6>H6</h6>
    </body></html>
    """
    md = html_to_markdown(html)
    assert "# Main Title" in md
    assert "First paragraph." in md
    assert "Second paragraph with **bold** and `code`." in md
    assert "## Section" in md
    assert "### Sub-section" in md
    assert "#### H4" in md and "##### H5" in md and "###### H6" in md
    assert "\n\n\n" not in md
    assert not md.endswith("\n")


def test_nested_unordered_and_ordered_lists() -> None:
    html = """
    <ul>
      <li>Alpha
        <ul>
          <li>Alpha one</li>
          <li>Alpha two</li>
        </ul>
      </li>
      <li>Beta</li>
    </ul>
    <ol start="2">
      <li>Second</li>
      <li>Third
        <ul><li>Nested bullet</li></ul>
      </li>
    </ol>
    """
    md = html_to_markdown(html)
    assert (
        "- Alpha\n"
        "  - Alpha one\n"
        "  - Alpha two\n"
        "- Beta"
    ) in md
    assert "2. Second" in md
    assert "3. Third\n   - Nested bullet" in md


def test_blockquote_and_code_block_with_language() -> None:
    html = """
    <blockquote>
      <p>Quoted <strong>idea</strong>.</p>
      <p>Continuation line.</p>
    </blockquote>
    <pre><code class="language-python">def hi():
    print("hi")
</code></pre>
    <pre>plain text block</pre>
    """
    md = html_to_markdown(html)
    assert "> Quoted **idea**." in md
    assert ">\n> Continuation line." in md
    assert '```python\ndef hi():\n    print("hi")\n```' in md
    assert "```\nplain text block\n```" in md


def test_html_table_converted_to_markdown_table() -> None:
    html = """
    <table>
      <thead><tr><th>Name</th><th>Score</th></tr></thead>
      <tbody>
        <tr><td>A | B</td><td>90</td></tr>
        <tr><td>C</td><td>80</td></tr>
      </tbody>
    </table>
    """
    md = html_to_markdown(html)
    expected = (
        "| Name | Score |\n"
        "| --- | --- |\n"
        "| A \\| B | 90 |\n"
        "| C | 80 |"
    )
    assert expected in md


def test_relative_links_and_images_absolutized_with_base_url() -> None:
    html = """
    <p>See <a href="/guide/intro">intro</a>, <a href="../next">next</a>,
    <a href="https://other.example/x">external</a>
    <img src="/img/pic.png" alt="Pic"></p>
    """
    md = html_to_markdown(html, base_url="https://example.com/blog/post.html")
    assert "[intro](https://example.com/guide/intro)" in md
    assert "[next](https://example.com/next)" in md
    assert "[external](https://other.example/x)" in md
    assert "![Pic](https://example.com/img/pic.png)" in md


def test_noise_nodes_are_removed() -> None:
    html = """
    <body>
      <nav>NAV_NOISE</nav>
      <style>.x { color: red; }</style>
      <script>console.log("JS_NOISE");</script>
      <noscript>NOSCRIPT_NOISE</noscript>
      <iframe>IFRAME_NOISE</iframe>
      <form><input value="FORM_NOISE"></form>
      <article>
        <h1>Keep title</h1>
        <p>Keep body.</p>
        <aside>ASIDE_NOISE</aside>
      </article>
      <footer>FOOTER_NOISE</footer>
    </body>
    """
    md = html_to_markdown(html)
    assert "Keep title" in md and "Keep body." in md
    for noise in (
        "NAV_NOISE",
        "JS_NOISE",
        "NOSCRIPT_NOISE",
        "IFRAME_NOISE",
        "FORM_NOISE",
        "ASIDE_NOISE",
        "FOOTER_NOISE",
        "color: red",
    ):
        assert noise not in md


def test_content_selector_priority_and_fallbacks() -> None:
    html = """
    <body>
      <main><p>MAIN_FALLBACK</p>
        <article>
          <p>ARTICLE_TEXT</p>
          <div class="post-content"><p>SELECTED_TEXT</p></div>
          <p>OUTSIDE_TEXT</p>
        </article>
      </main>
    </body>
    """
    selected = html_to_markdown(html, content_selector="div.post-content")
    assert "SELECTED_TEXT" in selected
    assert "ARTICLE_TEXT" not in selected and "OUTSIDE_TEXT" not in selected

    article = html_to_markdown(html)
    assert "ARTICLE_TEXT" in article
    assert "MAIN_FALLBACK" not in article

    main_only = html_to_markdown("<body><main><p>MAIN_TEXT</p></main></body>")
    assert "MAIN_TEXT" in main_only

    body_only = html_to_markdown("<p>BODY_TEXT</p>")
    assert "BODY_TEXT" in body_only


def test_mathjax_scripts_preserved() -> None:
    html = """
    <p>Inline <script type="math/tex">E = mc^2</script> and done.</p>
    <script type="math/tex; mode=display">\\int_0^1 x^2 dx</script>
    """
    md = html_to_markdown(html)
    assert "$E = mc^2$" in md
    assert "$$\n\\int_0^1 x^2 dx\n$$" in md
    assert "Inline $E = mc^2$ and done." in md


def test_katex_annotations_preserved_without_duplicate_rendering() -> None:
    html = """
    <p>LaTeX: <span class="katex"><span class="katex-mathml"><math>
      <semantics><annotation encoding="application/x-tex">a^2 + b^2 = c^2</annotation></semantics>
    </math></span><span class="katex-html" aria-hidden="true">a2+b2=c2</span></span></p>
    <span class="katex-display"><span class="katex"><span class="katex-mathml"><math>
      <semantics><annotation encoding="application/x-tex">\\sum_{i=1}^{n} i</annotation></semantics>
    </math></span><span class="katex-html">sigma_rendered</span></span></span>
    """
    md = html_to_markdown(html)
    assert "LaTeX: $a^2 + b^2 = c^2$" in md
    assert "a2+b2=c2" not in md
    assert "sigma_rendered" not in md
    assert "$$\n\\sum_{i=1}^{n} i\n$$" in md


def test_literal_dollar_formulas_preserved_and_currency_not_broken() -> None:
    html = "<p>Formula $x^2 + y^2$ and display $$a+b$$; price $5 and $6 stays.</p>"
    md = html_to_markdown(html)
    assert "$x^2 + y^2$" in md
    assert "$$a+b$$" in md
    assert "price $5 and $6 stays." in md


def test_count_words_mixed_languages() -> None:
    assert count_words("") == 0
    assert count_words("!!!") == 0
    assert count_words("Hello world") == 2
    assert count_words("It's a well-known fact") == 4
    assert count_words("Hello 世界") == 3
    assert count_words("AI时代已经到来") == 7
    assert count_words("日本語のテスト") == 7
    assert count_words("Python 3.11 与 中文") == 6


def test_lazy_exports_and_export_lightweight_boundary() -> None:
    assert callable(html_to_markdown) and callable(count_words)
    from yggdrasil.exporter.planner import plan_export

    plan = plan_export(REPO_ROOT / "sites", "target_static_html", sink="csv")
    assert not any(
        "capabilities/markdown.py" in rel for rel in plan.files
    ), "markdown capability must stay out of trimmed ygg-export deliverables"


def test_deeply_nested_html_does_not_recurse_error() -> None:
    """L2: 2000 nested divs/spans must not raise RecursionError."""
    depth = 2000
    html = "<html><body>" + "<div>" * depth + "deep content" + "</div>" * depth + "</body></html>"
    md = html_to_markdown(html)
    assert "deep content" in md

    inline_html = (
        "<html><body><p>"
        + "<span>" * depth
        + "inline deep"
        + "</span>" * depth
        + "</p></body></html>"
    )
    inline_md = html_to_markdown(inline_html)
    assert "inline deep" in inline_md
