from show_aggregator.robots import Rules, product_token

UA = "show-aggregator/0.1 (calendar feed builder)"


def test_product_token():
    assert product_token(UA) == "show-aggregator"


def test_wildcards_and_end_anchor():
    rules = Rules.parse("User-agent: *\nDisallow:/*?format=json\nDisallow: /private/\nDisallow: /*.pdf$\nAllow: /private/shows/\n")
    assert rules.allows(UA, "https://x.example/events")
    assert not rules.allows(UA, "https://x.example/events?format=json")
    assert not rules.allows(UA, "https://x.example/private/a")
    assert rules.allows(UA, "https://x.example/private/shows/a")  # the longer rule wins
    assert not rules.allows(UA, "https://x.example/files/menu.pdf")
    assert rules.allows(UA, "https://x.example/files/menu.pdf?download=1")


def test_named_group_takes_precedence_over_star():
    text = "User-agent: *\nDisallow: /\n\nUser-agent: Show-Aggregator\nDisallow: /admin/\n"
    rules = Rules.parse(text)
    assert rules.allows(UA, "https://x.example/events")
    assert not rules.allows(UA, "https://x.example/admin/x")
    assert not rules.allows("otherbot/1.0", "https://x.example/events")


def test_several_agents_share_one_group_and_empty_disallow_allows():
    rules = Rules.parse("User-agent: a\nUser-agent: show-aggregator\nDisallow: /x\n\nUser-agent: *\nDisallow:\n")
    assert not rules.allows(UA, "https://x.example/x/1")
    assert rules.allows("somebot", "https://x.example/x/1")


def test_robots_txt_itself_and_empty_files_are_allowed():
    assert Rules.parse("").allows(UA, "https://x.example/anything")
    assert Rules.deny_all().allows(UA, "https://x.example/robots.txt")
    assert not Rules.deny_all().allows(UA, "https://x.example/")


def test_comments_and_junk_lines_are_ignored():
    rules = Rules.parse("# hello\nUser-agent: * # everyone\nDisallow: /a # not this\nnonsense line\nSitemap: https://x.example/s.xml\n")
    assert not rules.allows(UA, "https://x.example/a")
    assert rules.allows(UA, "https://x.example/b")


def test_a_byte_order_mark_does_not_hide_the_first_group():
    rules = Rules.parse("\ufeffUser-agent: *\nDisallow: /private/\n")
    assert not rules.allows(UA, "https://x.example/private/a")


def test_a_rule_full_of_wildcards_is_matched_quickly():
    import time

    rules = Rules.parse("User-agent: *\nDisallow: /" + "*a" * 40 + "$\nDisallow: /*x*y*z\n")
    started = time.monotonic()
    assert rules.allows(UA, "https://x.example/" + "a" * 60 + "b")
    assert not rules.allows(UA, "https://x.example/" + "a" * 60)
    assert not rules.allows(UA, "https://x.example/1x2y3z4") and rules.allows(UA, "https://x.example/1z2y3x4")
    assert time.monotonic() - started < 1
