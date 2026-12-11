from app.utils.time_utils import utc_now
import os
from datetime import datetime
from app import db
def _testcase_count_cache():
    try:
        from flask import g, has_app_context
        if not has_app_context():
            return None
        cache = getattr(g, '_easyoj_testcase_counts', None)
        if cache is None:
            cache = {}
            g._easyoj_testcase_counts = cache
        return cache
    except (RuntimeError, ImportError):
        return None
class Problem(db.Model):
    __tablename__ = 'problem'
    __table_args__ = (
        db.Index('idx_problem_public_diff_id', 'is_public', 'difficulty', 'id'),
        db.Index('idx_problem_public_id', 'is_public', 'id'),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    input_description = db.Column(db.Text)
    output_description = db.Column(db.Text)
    sample_input = db.Column(db.Text)
    sample_output = db.Column(db.Text)
    time_limit = db.Column(db.Integer, default=1000)
    memory_limit = db.Column(db.Integer, default=256)
    difficulty = db.Column(db.String(20), default='medium')
    source = db.Column(db.String(200))
    is_public = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    submissions = db.relationship('Submission', backref='problem', lazy=True)
    @property
    def test_case_count(self):
        cache = _testcase_count_cache()
        if cache is not None and self.id in cache:
            return cache[self.id]
        from app.utils.file_utils import testcase_dir
        tc_dir = testcase_dir(self.id)
        count = 0
        try:
            ins, outs = set(), set()
            with os.scandir(tc_dir) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    stem, ext = os.path.splitext(entry.name)
                    if not stem.isdigit() or int(stem) <= 0 or str(int(stem)) != stem:
                        continue
                    ext_l = ext.lower()
                    if ext_l == '.in':
                        ins.add(stem)
                    elif ext_l == '.out':
                        outs.add(stem)
            count = len(ins & outs)
        except OSError:
            count = 0
        if cache is not None:
            cache[self.id] = count
        return count
    def get_test_cases(self):
        from app.utils.file_utils import load_test_cases
        return load_test_cases(self.id)
    def __repr__(self):
        return f'<Problem {self.id}: {self.title}>'
