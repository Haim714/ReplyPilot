"""Synthetic shape-only inputs for offline redaction tests. Never use for calls or messages."""


def phone(index):
    return '13' + f'{index:09d}'


def mock_key(index):
    return 'sk-' + f'NOT_A_REAL_TEST_KEY_{index:02d}'


ID_SAMPLE = '990000' + '20000230' + '0000'
CARD_SAMPLE = '62' + '0' * 16 + '1'
