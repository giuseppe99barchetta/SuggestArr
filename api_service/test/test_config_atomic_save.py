"""config.yaml must never be seen half written, nor lose an update made at the same time."""
import errno
import os
import threading
from unittest.mock import patch

import pytest
import yaml

from api_service.config import config as config_module


@pytest.fixture
def config_path(tmp_path):
    """A real config.yaml in a temp folder, with no database behind it."""
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump({'TMDB_API_KEY': 'keep-me', 'AUTH_MODE': 'enabled', 'DB_TYPE': 'postgres'}))
    with patch.object(config_module, 'CONFIG_PATH', str(path)), \
            patch.object(config_module, 'merge_db_integrations_into_flat', side_effect=lambda flat, *_: flat):
        config_module.invalidate_config_cache()
        yield path
    config_module.invalidate_config_cache()


@pytest.mark.parametrize('save', [
    lambda: config_module.save_env_vars(config_module.load_env_vars()),
    lambda: config_module.save_session_token('new-token'),
])
def test_a_failed_write_keeps_the_previous_file(config_path, save):
    before = config_path.read_text()

    def half_written(data, stream, **_):
        stream.write('TMDB_API')
        raise OSError('No space left on device')

    config_module.load_env_vars()
    with patch.object(config_module.yaml, 'safe_dump', half_written), \
            patch.object(config_module.yaml, 'dump', half_written), pytest.raises(OSError):
        save()
    assert config_path.read_text() == before
    assert [p.name for p in config_path.parent.iterdir()] == ['config.yaml']


def test_a_reader_during_a_save_never_sees_defaults(config_path):
    seen = []
    real_dump = yaml.safe_dump

    def slow_dump(data, stream, **kwargs):
        seen.append(config_module.load_env_vars(force_reload=True)['DB_TYPE'])
        return real_dump(data, stream, **kwargs)

    current = config_module.load_env_vars()
    with patch.object(config_module.yaml, 'safe_dump', slow_dump):
        config_module.save_env_vars(current)
    assert seen == ['postgres']


def test_two_sections_saved_together_both_survive(config_path):
    """Requests run concurrently: each section save reads the whole file and writes it back."""
    both_read = threading.Barrier(2)
    real_load = config_module.load_env_vars

    def load_then_wait(*args, **kwargs):
        config = real_load(*args, **kwargs)
        try:
            both_read.wait(0.5)
        except threading.BrokenBarrierError:
            pass
        return config

    with patch.object(config_module, 'load_env_vars', load_then_wait):
        threads = [threading.Thread(target=config_module.save_config_section, args=args) for args in (
            ('content_filters', {'FILTER_TMDB_THRESHOLD': 71}), ('advanced', {'SUBPATH': '/arr'}))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    saved = yaml.safe_load(config_path.read_text())
    assert (saved.get('FILTER_TMDB_THRESHOLD'), saved.get('SUBPATH')) == (71, '/arr')


def test_a_load_overtaken_by_a_save_is_not_cached(config_path):
    """A slow reader must not put the old settings back in the cache after a save."""
    real_parse = yaml.safe_load
    stale = {**config_module.load_env_vars(), 'SUBPATH': '/new'}
    config_module.invalidate_config_cache()

    def parse_then_save(stream):
        data = real_parse(stream)
        with patch.object(config_module.yaml, 'safe_load', real_parse):
            config_module.save_env_vars(stale)
        return data

    with patch.object(config_module.yaml, 'safe_load', parse_then_save):
        config_module.load_env_vars()
    assert config_module.load_env_vars()['SUBPATH'] == '/new'


def test_a_save_keeps_the_file_permissions(config_path):
    config_path.chmod(0o640)
    config_module.save_session_token('token')
    assert config_path.stat().st_mode & 0o777 == 0o640


def test_a_bind_mounted_config_file_is_still_saved(config_path):
    """Docker users may mount config.yaml itself: such a file cannot be renamed over."""
    with patch.object(config_module.os, 'replace', side_effect=OSError(errno.EBUSY, 'busy')):
        config_module.replace_config_file(lambda stream: stream.write('DB_TYPE: mysql\n'))
    assert config_path.read_text() == 'DB_TYPE: mysql\n'
    assert [p.name for p in config_path.parent.iterdir()] == ['config.yaml']


@pytest.mark.skipif(os.geteuid() == 0, reason='root can write anywhere')
def test_a_config_file_in_a_read_only_folder_is_still_saved(config_path):
    """config.yaml may be the only writable path of a container that does not run as root."""
    config_path.parent.chmod(0o555)
    try:
        config_module.save_session_token('token')
    finally:
        config_path.parent.chmod(0o755)
    assert yaml.safe_load(config_path.read_text())['SEER_SESSION_TOKEN'] == 'token'


def test_a_save_keeps_the_file_owner(config_path):
    """A server running as root must not take the file away from the user who edits it by hand."""
    other_groups = [group for group in os.getgroups() if group != config_path.stat().st_gid]
    if not other_groups:
        pytest.skip('needs a second group')
    os.chown(config_path, -1, other_groups[0])
    config_module.save_session_token('token')
    assert config_path.stat().st_gid == other_groups[0]


def test_a_file_whose_owner_cannot_be_kept_is_written_in_place(config_path):
    inode = config_path.stat().st_ino
    with patch.object(config_module.os, 'chown', side_effect=PermissionError(errno.EPERM, 'not permitted')):
        config_module.save_session_token('token')
    assert config_path.stat().st_ino == inode
    assert yaml.safe_load(config_path.read_text())['SEER_SESSION_TOKEN'] == 'token'
    assert [p.name for p in config_path.parent.iterdir()] == ['config.yaml']
