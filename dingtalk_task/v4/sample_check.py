"""Offline ordered-message example. No real conversation IDs or screen reads."""
from sync import Timeline
from test_account_fixture import TEST_ACCOUNT_UUID


def main():
    timeline = Timeline(':memory:', account_id=TEST_ACCOUNT_UUID)
    rows = [[None, 'self' if i in (2, 5) else 'other', '', f'Demo message {i}', None] for i in range(10)]
    for _ in range(3):
        timeline.ingest('Demo', rows, 'history')
    saved = timeline.db.execute('select direction,body from events order by position').fetchall()
    assert saved == [(row[1], row[3]) for row in rows]
    assert timeline.db.execute('select sum(eligible) from events').fetchone() == (0,)
    timeline.db.close()
    print('PASS 10 ordered, 3 polls')


if __name__ == '__main__':
    main()
