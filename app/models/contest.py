from threading import Lock
from sqlalchemy import event
from werkzeug.security import generate_password_hash
from app import db
from app.utils.time_utils import utc_now
_RANKLIST_CACHE_LOCK = Lock()
_RANKLIST_CACHE, _RANKLIST_CACHE_MAX_ENTRIES = ({}, 128)
_PENALTY_STATUSES = ('WA', 'TLE', 'MLE', 'OLE', 'RE')
class Contest(db.Model):
    __tablename__ = 'contest'
    __table_args__ = (
        db.Index('idx_contest_start_time', 'start_time'),
        db.Index('idx_contest_public_sealed_end', 'is_public', 'is_sealed', 'end_time'),
        db.Index('idx_contest_start_end', 'start_time', 'end_time'),
        db.Index('idx_contest_public_start_time', 'is_public', 'start_time'),
    )
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime, nullable=False)
    is_public = db.Column(db.Boolean, default=True)
    is_sealed = db.Column(db.Boolean, default=False)
    password = db.Column(db.String(256))
    max_participants = db.Column(db.Integer, default=0)
    close_registration_at_start = db.Column(db.Boolean, default=False, nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)
    creator = db.relationship('User', backref='created_contests')
    problems = db.relationship('ContestProblem', backref='contest', lazy=True, cascade='all, delete-orphan')
    participants = db.relationship('ContestParticipant', backref='contest', lazy=True, cascade='all, delete-orphan')
    submissions = db.relationship('Submission', backref='contest', lazy=True)
    def __repr__(self):
        return f'<Contest {self.id}: {self.title}>'
    @property
    def status(self):
        now = utc_now()
        if now < self.start_time:
            return 'Pending'
        elif now < self.end_time:
            return 'Running'
        else:
            return 'Ended'
    @property
    def participant_count(self):
        return db.session.query(db.func.count(ContestParticipant.id)).filter(ContestParticipant.contest_id == self.id, ContestParticipant.is_disqualified.is_(False)).scalar() or 0
    @property
    def is_registration_open(self):
        now = utc_now()
        if now >= self.end_time:
            return False
        if self.close_registration_at_start and now >= self.start_time:
            return False
        if self.max_participants == 0:
            return True
        return self.participant_count < self.max_participants
    @property
    def problem_list(self):
        return sorted(self.problems, key=lambda x: x.display_order)
    def get_ranklist(self):
        from sqlalchemy import and_, case
        sub_fp = db.session.query(
            db.func.count(Submission.id),
            db.func.max(Submission.id),
            db.func.max(Submission.judged_at),
            db.func.max(Submission.submitted_at),
            db.func.sum(case((Submission.status == 'AC', 1), else_=0)),
            db.func.sum(case((Submission.status.in_(_PENALTY_STATUSES), 1), else_=0)),
            db.func.sum(case((Submission.status.in_(('Pending', 'Queued', 'Judging')), 1), else_=0)),
            db.func.sum(case((Submission.status == 'CE', 1), else_=0)),
        ).filter(Submission.contest_id == self.id, Submission.submitted_at >= self.start_time, Submission.submitted_at <= self.end_time).one()
        part_fp = db.session.query(
            db.func.count(ContestParticipant.id),
            db.func.coalesce(db.func.sum(case((ContestParticipant.is_disqualified.is_(True), 1), else_=0)), 0),
            db.func.coalesce(db.func.sum(case((ContestParticipant.is_disqualified.is_(True), ContestParticipant.user_id), else_=0)), 0),
            db.func.coalesce(db.func.sum(case((ContestParticipant.is_disqualified.is_(True), ContestParticipant.user_id * ContestParticipant.user_id), else_=0)), 0),
            db.func.max(ContestParticipant.id),
        ).filter(ContestParticipant.contest_id == self.id).one()
        prob_rows = db.session.query(ContestProblem.id, ContestProblem.problem_id, ContestProblem.display_order).filter(ContestProblem.contest_id == self.id).order_by(ContestProblem.display_order.asc(), ContestProblem.id.asc()).all()
        fingerprint = (tuple(sub_fp), tuple(part_fp), tuple(((r.id, r.problem_id, r.display_order) for r in prob_rows)), self.start_time, self.end_time, bool(self.is_sealed))
        bind = db.session.get_bind()
        cache_key = (str(getattr(bind, 'url', id(bind))), self.id)
        with _RANKLIST_CACHE_LOCK:
            cached = _RANKLIST_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint:
            cached_rows = cached[1]
            if not cached_rows:
                return []
            user_ids = [row['user_id'] for row in cached_rows]
            users_by_id = {}
            for idx in range(0, len(user_ids), 400):
                for u in db.session.query(User).filter(User.id.in_(user_ids[idx:idx + 400])).all():
                    users_by_id[u.id] = u
            if len(users_by_id) == len(user_ids):
                return [{'rank': row['rank'], 'user': users_by_id[row['user_id']], 'solved': row['solved'], 'penalty': row['penalty'], 'problems': row['problems']} for row in cached_rows]
        participant_rows = db.session.query(ContestParticipant.user_id, User).join(User, User.id == ContestParticipant.user_id).filter(ContestParticipant.contest_id == self.id, ContestParticipant.is_disqualified.is_(False)).all()
        if not participant_rows:
            return []
        contest_problems = db.session.query(ContestProblem).filter(ContestProblem.contest_id == self.id).order_by(ContestProblem.display_order.asc(), ContestProblem.id.asc()).all()
        participant_ids = [user_id for user_id, _ in participant_rows]
        problem_ids = [cp.problem_id for cp in contest_problems]
        per_problem_stats = {}
        if problem_ids:
            base_stats_subquery = db.session.query(
                Submission.user_id.label('user_id'),
                Submission.problem_id.label('problem_id'),
                db.func.count(Submission.id).label('attempts'),
                db.func.min(case((Submission.status == 'AC', Submission.submitted_at), else_=None)).label('first_ac_time'),
                db.func.sum(case((Submission.status.in_(_PENALTY_STATUSES), 1), else_=0)).label('penalty_attempts'),
                db.func.sum(case((Submission.status.in_(('Pending', 'Queued', 'Judging')), 1), else_=0)).label('pending_attempts'),
                db.func.sum(case((Submission.status == 'CE', 1), else_=0)).label('ce_attempts'),
            ).join(
                ContestParticipant,
                and_(ContestParticipant.contest_id == self.id, ContestParticipant.user_id == Submission.user_id, ContestParticipant.is_disqualified.is_(False)),
            ).filter(
                Submission.contest_id == self.id,
                Submission.problem_id.in_(problem_ids),
                Submission.submitted_at >= self.start_time,
                Submission.submitted_at <= self.end_time,
            ).group_by(Submission.user_id, Submission.problem_id).subquery()
            first_ac_id_subquery = db.session.query(
                Submission.user_id.label('user_id'),
                Submission.problem_id.label('problem_id'),
                db.func.min(Submission.id).label('first_ac_id'),
            ).join(
                base_stats_subquery,
                and_(
                    Submission.user_id == base_stats_subquery.c.user_id,
                    Submission.problem_id == base_stats_subquery.c.problem_id,
                    Submission.submitted_at == base_stats_subquery.c.first_ac_time,
                ),
            ).filter(
                Submission.contest_id == self.id,
                Submission.status == 'AC',
                base_stats_subquery.c.first_ac_time.isnot(None),
            ).group_by(Submission.user_id, Submission.problem_id).subquery()
            base_rows = db.session.query(base_stats_subquery.c.user_id, base_stats_subquery.c.problem_id, base_stats_subquery.c.attempts, base_stats_subquery.c.first_ac_time, base_stats_subquery.c.penalty_attempts, base_stats_subquery.c.pending_attempts, base_stats_subquery.c.ce_attempts).all()
            wa_rows = db.session.query(
                Submission.user_id,
                Submission.problem_id,
                db.func.count(Submission.id).label('wa_before_ac'),
            ).join(
                base_stats_subquery,
                and_(Submission.user_id == base_stats_subquery.c.user_id, Submission.problem_id == base_stats_subquery.c.problem_id),
            ).join(
                first_ac_id_subquery,
                and_(Submission.user_id == first_ac_id_subquery.c.user_id, Submission.problem_id == first_ac_id_subquery.c.problem_id),
            ).filter(
                Submission.contest_id == self.id,
                base_stats_subquery.c.first_ac_time.isnot(None),
                Submission.status.in_(_PENALTY_STATUSES),
                Submission.submitted_at >= self.start_time,
                Submission.submitted_at <= self.end_time,
                db.or_(
                    Submission.submitted_at < base_stats_subquery.c.first_ac_time,
                    and_(
                        Submission.submitted_at == base_stats_subquery.c.first_ac_time,
                        Submission.id < first_ac_id_subquery.c.first_ac_id,
                    ),
                ),
            ).group_by(Submission.user_id, Submission.problem_id).all()
            wa_before_ac_map = {(row.user_id, row.problem_id): int(row.wa_before_ac or 0) for row in wa_rows}
            per_problem_stats = {(row.user_id, row.problem_id): {'attempts': int(row.attempts or 0), 'first_ac_time': row.first_ac_time, 'penalty_attempts': int(row.penalty_attempts or 0), 'pending_attempts': int(row.pending_attempts or 0), 'ce_attempts': int(row.ce_attempts or 0), 'wa_before_ac': wa_before_ac_map.get((row.user_id, row.problem_id), 0)} for row in base_rows}
        ranklist = []
        for user_id, user in participant_rows:
            solved, total_penalty, problem_status = (0, 0, {})
            for cp in contest_problems:
                stats = per_problem_stats.get((user_id, cp.problem_id))
                status, attempts, ac_time, penalty = (None, 0, None, 0)
                if stats:
                    attempts = stats['attempts']
                    first_ac_time = stats['first_ac_time']
                    if first_ac_time is not None:
                        status = 'AC'
                        solved += 1
                        ac_delta = first_ac_time - self.start_time
                        ac_time = max(0, int(ac_delta.total_seconds() / 60))
                        penalty = ac_time + stats['wa_before_ac'] * 20
                        total_penalty += penalty
                    elif stats['penalty_attempts'] > 0:
                        status = 'WA'
                    elif stats['pending_attempts'] > 0:
                        status = 'Pending'
                    elif stats['ce_attempts'] > 0:
                        status = 'CE'
                    else:
                        status = 'Failed'
                problem_status[cp.id] = {'status': status, 'attempts': attempts, 'ac_time': ac_time, 'penalty': penalty}
            ranklist.append({'user': user, 'solved': solved, 'penalty': total_penalty, 'problems': problem_status})
        ranklist.sort(key=lambda x: (-x['solved'], x['penalty'], x['user'].id))
        prev_score = None
        current_rank = 0
        for idx, item in enumerate(ranklist, start=1):
            score = (item['solved'], item['penalty'])
            if score != prev_score:
                current_rank = idx
                prev_score = score
            item['rank'] = current_rank
        cached_payload = [{'rank': item['rank'], 'user_id': item['user'].id, 'solved': item['solved'], 'penalty': item['penalty'], 'problems': {k: dict(v) for k, v in item['problems'].items()}} for item in ranklist]
        with _RANKLIST_CACHE_LOCK:
            if len(_RANKLIST_CACHE) >= _RANKLIST_CACHE_MAX_ENTRIES:
                _RANKLIST_CACHE.clear()
            _RANKLIST_CACHE[cache_key] = (fingerprint, cached_payload)
        return ranklist
    def get_problem_status(self, user_id):
        from sqlalchemy import case
        contest_problems = db.session.query(ContestProblem).filter(ContestProblem.contest_id == self.id).all()
        if not contest_problems:
            return {}
        problem_ids = [cp.problem_id for cp in contest_problems]
        aggregate_rows = db.session.query(
            Submission.problem_id.label('problem_id'),
            db.func.count(Submission.id).label('attempts'),
            db.func.min(case((Submission.status == 'AC', Submission.submitted_at), else_=None)).label('first_ac_time'),
            db.func.sum(case((Submission.status.in_(_PENALTY_STATUSES), 1), else_=0)).label('penalty_attempts'),
            db.func.sum(case((Submission.status.in_(('Pending', 'Queued', 'Judging')), 1), else_=0)).label('pending_attempts'),
            db.func.sum(case((Submission.status == 'CE', 1), else_=0)).label('ce_attempts'),
        ).filter(Submission.contest_id == self.id, Submission.user_id == user_id, Submission.problem_id.in_(problem_ids), Submission.submitted_at >= self.start_time, Submission.submitted_at <= self.end_time).group_by(Submission.problem_id).all()
        aggregate_map = {row.problem_id: {'attempts': int(row.attempts or 0), 'first_ac_time': row.first_ac_time, 'penalty_attempts': int(row.penalty_attempts or 0), 'pending_attempts': int(row.pending_attempts or 0), 'ce_attempts': int(row.ce_attempts or 0)} for row in aggregate_rows}
        result = {}
        for cp in contest_problems:
            status, attempts, ac_time = (None, 0, None)
            stats = aggregate_map.get(cp.problem_id)
            if stats:
                attempts = stats['attempts']
                first_ac_time = stats['first_ac_time']
                if first_ac_time is not None:
                    status = 'AC'
                    ac_delta = first_ac_time - self.start_time
                    ac_time = max(0, int(ac_delta.total_seconds() / 60))
                elif stats['penalty_attempts'] > 0:
                    status = 'WA'
                elif stats['pending_attempts'] > 0:
                    status = 'Pending'
                elif stats['ce_attempts'] > 0:
                    status = 'CE'
                else:
                    status = 'Failed'
            result[cp.id] = {'status': status, 'attempts': attempts, 'ac_time': ac_time}
        return result
from app.models.contest_participant import ContestParticipant
from app.models.contest_problem import ContestProblem
from app.models.submission import Submission
from app.models.user import User
@event.listens_for(Contest.password, 'set', retval=True)
def _hash_contest_password(target, value, oldvalue, initiator):
    if not value or (isinstance(value, str) and (not value.strip())):
        return None
    if isinstance(value, str) and value.startswith(('scrypt:', 'pbkdf2:', 'argon2:')):
        return value
    return generate_password_hash(value)
