from tests.utils import login_admin
from tests.utils import set_locale


def test_admin_pages_have_english_fixed_text(client, app):
    login_admin(client, 'i18n_admin', email='i18n-admin@example.com', create=True)
    set_locale(client, 'en')

    for path in (
        '/admin/dashboard',
        '/admin/problems',
        '/admin/contests',
        '/admin/users',
        '/admin/submissions',
        '/admin/judge_status',
    ):
        body = client.get(path).get_data(as_text=True)
        assert 'Administration' in body
        assert 'Dashboard' in body
        assert 'Problems' in body

    assert 'Judge monitor' in client.get('/admin/judge_status').get_data(as_text=True)


def test_admin_pages_have_chinese_fixed_text_and_keep_route_access(client, app):
    login_admin(client, 'i18n_admin', email='i18n-admin@example.com', create=True)
    set_locale(client, 'zh-CN')

    dashboard = client.get('/admin/dashboard').get_data(as_text=True)
    users = client.get('/admin/users').get_data(as_text=True)
    problems = client.get('/admin/problems').get_data(as_text=True)
    contests = client.get('/admin/contests').get_data(as_text=True)
    submissions = client.get('/admin/submissions').get_data(as_text=True)
    judge_status = client.get('/admin/judge_status').get_data(as_text=True)

    assert '管理后台' in dashboard
    assert '仪表盘' in dashboard
    assert '用户管理' in users
    assert '题目管理' in problems
    assert '竞赛管理' in contests
    assert '提交记录' in submissions
    assert '判题监控' in judge_status
    assert 'Administration' not in dashboard


def test_admin_validation_flash_is_translated(client, app):
    login_admin(client, 'i18n_admin', email='i18n-admin@example.com', create=True)
    set_locale(client, 'en')
    english = client.post('/admin/problem/create', data={}, follow_redirects=True).get_data(
        as_text=True
    )
    set_locale(client, 'zh-CN')
    chinese = client.post('/admin/problem/create', data={}, follow_redirects=True).get_data(
        as_text=True
    )

    assert 'Title and description are required.' in english
    assert '标题和描述不能为空' in chinese
