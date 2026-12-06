"""Alias suggestions (dakc.claims.aliases): names that likely mean the same thing, and the
look-alikes that must not be grouped."""

from dakc.claims.aliases import alias_candidates, as_toml


def groups(names: dict[str, int]) -> dict[str, set[str]]:
    return {g.canonical: set(g.names) for g in alias_candidates(names)}


def test_qualifiers_adjectives_and_acronyms_are_grouped():
    got = groups({
        "Section 377 IPC": 127, "Section 377": 2, "Section 377 of the Indian Penal Code": 3,
        "Indian Penal Code": 6, "Indian Penal Code, 1860": 1,
        "Indian Constitution": 8, "Constitution of India": 8,
        "Supreme Court of Canada": 2, "Canadian Supreme Court": 6,
        "US Supreme Court": 6, "United States Supreme Court": 2,
        "Law Commission of India": 3, "Law Commission": 1,
    })
    assert got["Section 377 IPC"] == {"Section 377", "Section 377 of the Indian Penal Code"}
    assert got["Indian Penal Code"] == {"Indian Penal Code, 1860"}
    assert got["Indian Constitution"] == {"Constitution of India"}  # most claims, then the shorter name
    assert got["Canadian Supreme Court"] == {"Supreme Court of Canada"}
    assert got["US Supreme Court"] == {"United States Supreme Court"}
    assert got["Law Commission of India"] == {"Law Commission"}


def test_look_alikes_are_not_grouped():
    got = groups({
        # "Supreme Court" has qualifiers that disagree: it is linked to none of them
        "Supreme Court": 16, "Supreme Court of India": 9, "Supreme Court of Nepal": 1,
        # an acronym that stands for two different things here
        "ECHR": 3, "European Court of Human Rights": 5, "European Convention on Human Rights": 4,
        # "of ..." narrows a common noun
        "fundamental rights": 9, "fundamental rights of dignity and privacy": 1,
        # a longer name that is not a qualifier
        "Kafka": 4, "Kafka Streams": 3, "Wolfenden Committee": 8, "Wolfenden report": 1,
    })
    assert got == {}


def test_names_already_aliased_are_left_out_and_toml_is_ready_to_paste():
    from dakc.hashing import entity_key

    names = {"Section 377 IPC": 5, "Section 377": 2}
    assert alias_candidates(names, {entity_key("Section 377")}) == []
    assert as_toml(alias_candidates(names)) == '[aliases]\n"Section 377" = "Section 377 IPC"\n'


def test_years_case_names_and_common_phrases_do_not_make_aliases():
    got = groups({
        "Penal Code": 5, "Penal Code of 1837": 2, "Penal Code, 1860": 3,  # two codes
        "Transgender Persons Bill, 2019": 4, "Transgender Persons Bill, 2016": 2, "Transgender Persons Bill": 1,
        "Chief Justice": 3, "Chief Justice of Andhra Pradesh v. L.V.A. Dixitulu": 1,  # a case
        "MSM": 9, "majoritarian social morality": 1,  # an acronym is a proper name's
        "Indian Penal Code": 6, "Indian Penal Code, 1860": 1, "IPC": 4,  # one year, and the acronym: one code
    })
    assert got == {"Indian Penal Code": {"Indian Penal Code, 1860", "IPC"}}
