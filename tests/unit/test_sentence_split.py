"""split_sentences: legal and bibliographic abbreviations, initials and paragraph numbers."""

import pytest

from dakc.parsing import split_sentences


@pytest.mark.parametrize("text, expected", [
    ("In Naz Foundation v. Government of NCT of Delhi, the court held so. It was 2009.",
     ["In Naz Foundation v. Government of NCT of Delhi, the court held so.", "It was 2009."]),
    ("Criminal Appeal No. 10972 of 2013 was heard. The bench sat.",
     ["Criminal Appeal No. 10972 of 2013 was heard.", "The bench sat."]),
    ("See Romer v. Evans, 517 U.S. 620 (1996). The Court agreed.", ["See Romer v. Evans, 517 U.S. 620 (1996).", "The Court agreed."]),
    ("G.S. Singhvi, J. delivered it. A. M. Khanwilkar agreed.", ["G.S. Singhvi, J. delivered it.", "A. M. Khanwilkar agreed."]),
    ("He wrote (p. 57) that tribes were branded. Dr. Rao disagreed.", ["He wrote (p. 57) that tribes were branded.", "Dr. Rao disagreed."]),
    ("15. The petitioner argued that the law is bad. 16. The respondent replied.",
     ["15. The petitioner argued that the law is bad.", "16. The respondent replied."]),
    ("It ends here. Ibid. Version 2.0 shipped.", ["It ends here.", "Ibid.", "Version 2.0 shipped."]),
])
def test_sentences_are_not_split_after_abbreviations_or_initials(text, expected):
    assert split_sentences(text) == expected
