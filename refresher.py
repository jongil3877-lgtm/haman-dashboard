"""HPC annual driver training. Only encrypted initialization data belongs in git."""
from contextlib import contextmanager
from datetime import datetime, date
from zoneinfo import ZoneInfo
from pathlib import Path
import base64, json, os, re, sqlite3
from cryptography.fernet import Fernet, InvalidToken
import streamlit as st

SEED = Path(__file__).with_name('training.seed')
TYPES = {'pdf': b'%PDF-', 'jpg': b'\xff\xd8\xff', 'png': b'\x89PNG\r\n\x1a\n'}
STATES = ['미이수', '이수', '면제']
MAX_FILE = 5 * 1024**2


def setting(name):
    try:
        return st.secrets.get(name) or os.getenv(name)
    except FileNotFoundError:
        return os.getenv(name)


def today():
    return datetime.now(ZoneInfo('Asia/Seoul')).date()


def unlock(key):
    try:
        cipher = Fernet(key.strip().encode())
        return cipher, json.loads(cipher.decrypt(SEED.read_bytes()))
    except (InvalidToken, ValueError, TypeError):
        raise ValueError('관리자 키를 확인해 주세요.') from None


@contextmanager
def database():
    url = setting('TRAINING_DATABASE_URL')
    if url:
        import psycopg
        db = psycopg.connect(url, connect_timeout=7)
    else:
        folder = Path.home() / '.hpc_training'
        folder.mkdir(mode=0o700, exist_ok=True)
        db = sqlite3.connect(folder / 'records.db', timeout=8)
    try:
        with db:
            def run(sql, args=()):
                return db.execute(sql.replace('?', '%s') if url else sql, args)
            run('''CREATE TABLE IF NOT EXISTS hpc_training(
                yr INTEGER, vehicle TEXT, status TEXT NOT NULL, finished TEXT NOT NULL,
                note TEXT NOT NULL, ext TEXT NOT NULL, attachment BYTEA NOT NULL,
                rev INTEGER NOT NULL, PRIMARY KEY(yr,vehicle))''')
            yield run
    finally:
        db.close()


def initialize(run, seed, year=2026):
    for v, status, day, note in seed:
        run('INSERT INTO hpc_training VALUES (?,?,?,?,?,?,?,0) ON CONFLICT DO NOTHING',
            (year,v,status,day,note,'',b''))


def records(run, year):
    return run('''SELECT vehicle,status,finished,note,ext,rev FROM hpc_training
                  WHERE yr=? ORDER BY CASE status WHEN '미이수' THEN 0 WHEN '이수' THEN 1 ELSE 2 END,
                  vehicle''',(year,)).fetchall()


def validate(year,v,status,day,note,ext,data):
    if not re.fullmatch(r'[0-9]{4}',v) or not 2026 <= year <= 2100:
        raise ValueError('차량번호 뒤 네 자리를 입력하세요.')
    if status not in STATES or len(note)>150:
        raise ValueError('상태 또는 메모를 확인하세요.')
    if status=='이수':
        if not day or date.fromisoformat(day).year!=year or date.fromisoformat(day)>today():
            raise ValueError('선택한 연도의 실제 이수일을 입력하세요. 미래 날짜는 등록할 수 없습니다.')
    elif day or data:
        raise ValueError('이수일과 수료증은 이수 상태에서만 등록할 수 있습니다.')
    if ext or data:
        if ext not in TYPES or not data.startswith(TYPES[ext]) or len(data)>MAX_FILE:
            raise ValueError('5MB 이하 PDF, JPG, PNG 파일을 선택해 주세요.')


def save(run, year,v,status,day,note,ext,data,rev):
    validate(year,v,status,day,note,ext,data)
    if rev is None:
        inserted=run('INSERT INTO hpc_training VALUES (?,?,?,?,?,?,?,1) ON CONFLICT DO NOTHING',
                     (year,v,status,day,note,ext,data))
        if not inserted.rowcount:
            raise ValueError('이미 등록된 차량입니다.')
    else:
        changed=run('''UPDATE hpc_training SET status=?, finished=?, note=?, ext=?, attachment=?, rev=rev+1
                       WHERE yr=? AND vehicle=? AND rev=?''',(status,day,note,ext,data,year,v,rev))
        if not changed.rowcount:
            raise ValueError('다른 관리자가 수정했습니다. 다시 조회해 주세요.')


def export_data(run, cipher):
    items=[]
    for year,v,state,day,note,ext,data in run('SELECT yr,vehicle,status,finished,note,ext,attachment FROM hpc_training'):
        items.append([year,v,state,day,note,ext,base64.b64encode(data).decode()])
    return cipher.encrypt(json.dumps(items,ensure_ascii=False).encode())


def restore(run, cipher, blob):
    if run('SELECT count(*) FROM hpc_training WHERE rev>0 OR yr<>2026').fetchone()[0]:
        raise ValueError('기존 수정 내역이 있어 복원을 중단했습니다. 초기 상태에서만 복원 가능합니다.')
    items=json.loads(cipher.decrypt(blob))
    if not items:
        raise ValueError('빈 백업입니다.')
    for year,v,state,day,note,ext,encoded in items:
        data=base64.b64decode(encoded,validate=True)
        validate(year,v,state,day,note,ext,data)
        run('''INSERT INTO hpc_training VALUES (?,?,?,?,?,?,?,1)
               ON CONFLICT(yr,vehicle) DO UPDATE SET status=excluded.status,finished=excluded.finished,
               note=excluded.note,ext=excluded.ext,attachment=excluded.attachment,rev=hpc_training.rev+1
               WHERE hpc_training.rev=0''',(year,v,state,day,note,ext,data))


def refresh(message):
    st.session_state['rt_message']=message
    st.session_state.pop('rt_backup',None)
    st.rerun()


def summary(year,done,missing,exempt,certs):
    target=done+missing
    rate=f'{done/target:.0%}' if target else '—'
    with st.container(border=True):
        st.markdown(f'**🚚 {year}년 운수종사자 보수교육**　·　전체 {target+exempt}대')
        for col,(label,value) in zip(st.columns(4),[('이수율',rate),('이수',done),('미이수',missing),('면제',exempt)]):
            col.metric(label,value)
        st.progress(done/target if target else 0)
        st.caption(f'교육 대상 {target}대 · 면제 제외　|　수료증 등록 {certs}건　|　차량별 관리는 왼쪽 운수종사자 보수교육 메뉴')


def editor(year, row, cipher):
    v,state,day,note,ext,rev=row
    tag=f'{year}_{v}_{rev}'
    st.markdown(f'#### {v} 차량 · {year}년')
    existing=b''
    if ext:
        with database() as run:
            result=run('SELECT attachment FROM hpc_training WHERE yr=? AND vehicle=? AND rev=?',(year,v,rev)).fetchone()
        if not result:
            st.warning('기록이 변경되었습니다. 다시 조회하세요.')
            return
        existing=bytes(result[0])
        st.download_button('등록 수료증 내려받기',existing,f'{year}_{v}.{ext}',key='down'+tag)
    a,b=st.columns(2)
    status=a.radio('교육 상태',STATES,index=STATES.index(state),horizontal=True,key='status'+tag)
    completed=status=='이수'
    new_date=b.date_input('이수일',value=date.fromisoformat(day) if day else None,
                          min_value=date(year,1,1),max_value=date(year,12,31),
                          disabled=not completed,key='day'+tag)
    memo=st.text_input('메모',note,max_chars=150,key='memo'+tag,placeholder='면제 사유나 확인사항 등')
    file=st.file_uploader('수료증 첨부 또는 교체 · PDF / JPG / PNG · 5MB 이하',
                          type=['pdf','png','jpg','jpeg'],disabled=not completed,key='file'+tag)
    remove=bool(ext) and st.checkbox('기존 수료증 삭제',key='remove'+tag)
    if not completed and state=='이수':
        st.warning('이수 상태 해제 시 기존 이수일이 지워집니다. 첨부가 있다면 삭제 여부도 확인하세요.')
    if st.button('변경 저장',type='primary',key='save'+tag):
        if remove:
            ext,existing='',b''
        if file and completed:
            ext=file.name.rsplit('.',1)[-1].lower()
            ext='jpg' if ext=='jpeg' else ext
            existing=file.getvalue()
        with database() as run:
            save(run,year,v,status,new_date.isoformat() if new_date and completed else '',memo,ext,existing,rev)
        refresh(f'{year}년 {v} 차량을 {status} 상태로 저장했습니다.')


def manage(year,rows,cipher):
    if not setting('TRAINING_DATABASE_URL'):
        st.warning('서버 임시 저장소 사용 중입니다. 재배포·서버 초기화에 대비해 변경 후 암호화 백업을 내려받으세요.')
    with st.expander('연도별 차량 등록 · 이전 연도 명단 복사',expanded=not rows):
        with st.form(f'add_{year}'):
            v=st.text_input('차량번호 뒤 4자리',max_chars=4)
            if st.form_submit_button('미이수 차량 추가'):
                with database() as run:
                    save(run,year,v.strip(),'미이수','','','',b'',None)
                refresh('차량을 추가했습니다.')
        if year>2026:
            st.caption('이전 연도 차량번호만 복사합니다. 기존 기록은 유지하며 새 차량은 모두 미이수로 시작합니다.')
            if st.button(f'{year-1}년 명단 가져오기'):
                with database() as run:
                    prev=records(run,year-1)
                    if not prev:
                        raise ValueError('이전 연도 명단이 없습니다.')
                    initialize(run,[(r[0],'미이수','','') for r in prev],year)
                refresh('이전 연도 명단을 반영했습니다.')
    with st.expander('전체 연도 백업 및 복원'):
        st.caption('수료증까지 포함됩니다. 관리자 키와 별도로 안전하게 보관하세요. 복원은 초기 상태에서만 가능합니다.')
        if st.button('암호화 백업 만들기'):
            with database() as run:
                st.session_state.rt_backup=export_data(run,cipher)
        if 'rt_backup' in st.session_state:
            st.download_button('백업 내려받기',st.session_state.rt_backup,f'haman-{today()}.hpc')
        file=st.file_uploader('이전 백업 선택',type=['hpc'])
        if file and st.button('백업 복원'):
            with database() as run:
                restore(run,cipher,file.getvalue())
            refresh('백업을 복원했습니다.')


def _render(compact):
    admin=st.session_state.get('rt_key')
    default=setting('TRAINING_KEY')
    if not compact:
        st.header('운수종사자 보수교육')
        if 'rt_message' in st.session_state:
            st.success(st.session_state.pop('rt_message'))
        if admin:
            if st.button('관리자 모드 종료'):
                for k in ['rt_key','rt_backup']:
                    st.session_state.pop(k,None)
                st.rerun()
        else:
            with st.expander('관리자 모드 · 최초 명단 불러오기'):
                with st.form('rt_login',clear_on_submit=True):
                    key=st.text_input('보수교육 관리자 키',type='password')
                    if st.form_submit_button('관리자 모드 열기'):
                        unlock(key)
                        st.session_state.rt_key=key.strip()
                        st.rerun()
    with database() as run:
        if admin or default:
            cipher,seed=unlock(admin or default)
            if not run('SELECT 1 FROM hpc_training WHERE yr=2026 LIMIT 1').fetchone():
                initialize(run,seed)
        years=[r[0] for r in run('SELECT DISTINCT yr FROM hpc_training ORDER BY yr DESC').fetchall()]
        if not years:
            summary(2026,25,0,16,0)
            st.caption('2026년 엑셀 기준 · 관리자가 최초 1회 관리자 키를 입력하면 차량별 내역이 열립니다.')
            return
        current=today().year
        if compact:
            year=max([y for y in years if y<=current] or years)
        else:
            choices=sorted(set(years)|set(range(2026,max(current+2,2028))),reverse=True)
            year=st.selectbox('조회 연도',choices,index=choices.index(current if current in years else 2026),
                              format_func=lambda y:f'{y}년',key='rt_year')
        rows=records(run,year)
    summary(year,sum(r[1]=='이수' for r in rows),sum(r[1]=='미이수' for r in rows),
            sum(r[1]=='면제' for r in rows),sum(bool(r[4]) for r in rows))
    if compact:
        return
    if admin:
        manage(year,rows,cipher)
    if not rows:
        st.info('등록된 차량이 없습니다. 관리자가 차량을 추가하거나 전년도 명단을 가져올 수 있습니다.')
        return
    left,right=st.columns(2)
    q=left.text_input('차량번호 검색',placeholder='뒤 4자리',key=f'rt_search{year}').strip()
    state=right.selectbox('상태 필터',['전체',*STATES,'이수 · 수료증 없음'],key=f'rt_filter{year}')
    subset=[r for r in rows if q in r[0] and (state=='전체' or state==r[1] or
            (state=='이수 · 수료증 없음' and r[1]=='이수' and not r[4]))]
    if not subset:
        st.info('조건에 맞는 차량이 없습니다.')
        return
    st.markdown(f'**차량별 현황 · {len(subset)}대**')
    st.dataframe([{'차량번호':v,'교육 상태':s,'이수일':day or '—',
                   '수료증':'첨부됨' if ext else ('—' if s=='면제' else '미첨부'),
                   **({'메모':note} if admin else {})} for v,s,day,note,ext,_ in subset],
                 hide_index=True,use_container_width=True)
    if admin:
        options={r[0]:r for r in subset}
        v=st.selectbox('관리할 차량',list(options),key=f'edit{year}')
        editor(year,options[v],cipher)
    else:
        st.caption('상태 변경과 수료증 첨부·다운로드는 관리자 모드에서 가능합니다.')


def render_training(compact=False):
    try:
        _render(compact)
    except ValueError as e:
        st.error(str(e))
    except InvalidToken:
        st.error('백업 파일과 관리자 키가 일치하지 않습니다.')
    except Exception:
        st.error('보수교육 저장소에 연결할 수 없습니다. 관리자에게 설정 확인을 요청하세요.')
