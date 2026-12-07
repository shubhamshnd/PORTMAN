"""Tests for MBCT01 auto-creation from MBC01, per-table completion, and pending count.
Run: python test_mbct01_completion.py"""
import json
from contextlib import contextmanager
from unittest.mock import patch

import app as flask_app
from modules.MBC01 import model as mbc01_model
from modules.MBCT01 import model as mbct01_model


class FakeCursor:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.queries = []
        self._row = None
        self._rows = []

    def execute(self, sql, params=None):
        self.queries.append((' '.join(sql.split()), params))
        ans = self.answers.pop(0) if self.answers else None
        if isinstance(ans, list):
            self._rows = ans
            self._row = ans[0] if ans else None
        else:
            self._row = ans
            self._rows = [ans] if ans is not None else []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, cursor):
        self.cur = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


@contextmanager
def patched_db(module_obj, answers):
    cur = FakeCursor(answers)
    conn = FakeConn(cur)
    with patch.object(module_obj, 'get_db', return_value=conn), \
         patch.object(module_obj, 'get_cursor', return_value=cur):
        yield conn, cur


def test_mbc01_save_header_auto_creates_mbct01_on_insert():
    # 1) get_next_doc_num SELECT MAX(...) -> {'max': 5}
    # 2) INSERT INTO mbc_header ... RETURNING id -> {'id': 101}
    # 3) SELECT to_regclass('public.mbct01_header') -> {'tbl': 'mbct01_header'}
    # 4) INSERT INTO mbct01_header ... -> None
    cur_doc = FakeCursor([{'max': 5}])
    conn_doc = FakeConn(cur_doc)
    cur_save = FakeCursor([{'id': 101}, {'tbl': 'mbct01_header'}, None])
    conn_save = FakeConn(cur_save)

    conns = [conn_save, conn_doc]
    curs = [cur_save, cur_doc]

    with patch.object(mbc01_model, 'get_db', side_effect=lambda: conns.pop(0)), \
         patch.object(mbc01_model, 'get_cursor', side_effect=lambda c: curs.pop(0)):
        row_id, doc_num = mbc01_model.save_header(
            {'doc_series': 'MBC26-27', 'mbc_name': 'JSW TEST', 'created_by': 'marine'},
            creator_info={'user_id': 7, 'username': 'marine'},
        )

    assert row_id == 101
    assert doc_num == 'MBC26270006'
    assert conn_save.committed
    assert conn_save.closed
    assert len(cur_save.queries) == 3
    sql_mbct, params_mbct = cur_save.queries[2]
    assert 'INSERT INTO mbct01_header' in sql_mbct
    assert params_mbct[0] == 101
    assert json.loads(params_mbct[1]) == {'user_id': 7, 'username': 'marine'}


def test_mbc01_save_header_update_does_not_reinsert_mbct01():
    with patched_db(mbc01_model, [None]) as (conn, cur):
        row_id, _ = mbc01_model.save_header({'id': 101, 'mbc_name': 'JSW UPDATED'})

    assert row_id == 101
    assert len(cur.queries) == 1
    assert 'UPDATE mbc_header' in cur.queries[0][0]
    assert conn.committed


def test_set_section_completion_states_and_pending_count():
    # Partial completion -> is_completed False
    with patched_db(mbct01_model, [
        {'id': 101, 'created_by': 'marine'},
        {'anchorage_completed': True, 'port_activity_completed': False, 'tug_activity_completed': False},
        {'cnt': 4},
    ]) as (conn, cur):
        res = mbct01_model.set_section_completion(101, 'anchorage', True)

    assert res == {
        'mbc_id': 101,
        'anchorage_completed': True,
        'port_activity_completed': False,
        'tug_activity_completed': False,
        'is_completed': False,
        'pending_count': 4,
    }
    assert 'INSERT INTO mbct01_header' in cur.queries[1][0]
    assert 'anchorage_completed' in cur.queries[1][0]
    assert conn.committed and conn.closed

    # All three completed -> is_completed True
    with patched_db(mbct01_model, [
        {'id': 101, 'created_by': 'marine'},
        {'anchorage_completed': True, 'port_activity_completed': True, 'tug_activity_completed': True},
        {'cnt': 3},
    ]) as (conn, cur):
        res = mbct01_model.set_section_completion(101, 'tug_activity', True)

    assert res['is_completed'] is True
    assert res['pending_count'] == 3

    # Invalid section rejected
    try:
        mbct01_model.set_section_completion(101, 'bogus_table', True)
        assert False, 'Expected ValueError for invalid section'
    except ValueError:
        pass


def test_mbct01_routes_data_and_complete():
    from modules.MBCT01 import views as mbct01_views

    client = flask_app.app.test_client()

    # Unauthenticated complete request -> 401
    resp = client.post('/api/module/MBCT01/complete', json={'mbc_id': 101, 'section': 'anchorage', 'completed': True})
    assert resp.status_code == 401

    # Authenticated without edit/add permission -> 403
    with client.session_transaction() as sess:
        sess['user_id'] = 2
        sess['username'] = 'viewer'
        sess['is_admin'] = False

    with patch.object(mbct01_views, 'get_permissions', return_value={'can_read': 1, 'can_add': 0, 'can_edit': 0, 'can_delete': 0}):
        resp = client.post('/api/module/MBCT01/complete', json={'mbc_id': 101, 'section': 'anchorage', 'completed': True})
        assert resp.status_code == 403

    # Authenticated with edit permission -> 200
    with patch.object(mbct01_views, 'get_permissions', return_value={'can_read': 1, 'can_add': 0, 'can_edit': 1, 'can_delete': 0}), \
         patch.object(mbct01_views, 'set_section_completion', return_value={
             'mbc_id': 101,
             'anchorage_completed': True,
             'port_activity_completed': True,
             'tug_activity_completed': True,
             'is_completed': True,
             'pending_count': 2,
         }):
        resp = client.post('/api/module/MBCT01/complete', json={'mbc_id': 101, 'section': 'tug_activity', 'completed': True})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['success'] is True
        assert body['is_completed'] is True
        assert body['pending_count'] == 2

    # /api/module/MBCT01/data returns pending_count and supports completion_status filter
    sample_rows = [{
        'mbct01_id': 1,
        'id': 101,
        'operation_type': 'Import',
        'doc_num': 'MBC26270001',
        'doc_series': 'MBC26-27',
        'doc_date': '2026-12-07',
        'mbc_name': 'JSW TEST',
        'load_port': 'JSW JAIGAD PORT',
        'cargo_type': 'IBRM',
        'cargo_name': 'BRBF Fines',
        'bl_quantity': 7500,
        'quantity_uom': 'MT',
        'doc_status': 'Draft',
        'created_by': {'username': 'marine'},
        'anchorage_completed': False,
        'port_activity_completed': False,
        'tug_activity_completed': False,
        'is_completed': False,
    }]
    with patched_db(mbct01_views, [sample_rows, {'cnt': 5}]) as (conn, cur), \
         patch.object(mbct01_model, 'get_pending_count', return_value=5):
        # Note: views imports get_pending_count directly, so patch views.get_pending_count
        pass

    with patched_db(mbct01_views, [{'cnt': 1}, sample_rows]) as (conn, cur):
        with patch.object(mbct01_views, 'get_pending_count', return_value=5):
            filt = json.dumps([{'field': 'completion_status', 'type': 'multi', 'values': ['Pending']}])
            resp = client.get(f'/api/module/MBCT01/data?page=1&size=20&filters={filt}')
            assert resp.status_code == 200
            body = resp.get_json()
            assert body['pending_count'] == 5
            assert body['total'] == 1
            assert body['last_page'] == 1
            assert body['data'][0]['created_by'] == 'marine'
            assert body['data'][0]['is_completed'] is False
            assert 'NOT (COALESCE(h.anchorage_completed, FALSE)' in cur.queries[1][0]


if __name__ == '__main__':
    test_mbc01_save_header_auto_creates_mbct01_on_insert()
    test_mbc01_save_header_update_does_not_reinsert_mbct01()
    test_set_section_completion_states_and_pending_count()
    test_mbct01_routes_data_and_complete()
    print('ALL TESTS PASSED')
