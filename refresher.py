"""HPC annual driver training. Only encrypted initialization data belongs in git."""
from contextlib import contextmanager
from datetime import datetime, date
from zoneinfo import ZoneInfo
from pathlib import Path
import base64, json, os, re, sqlite3, hashlib, time
import pandas as pd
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
            run("""CREATE TABLE IF NOT EXISTS hpc_training_admin(
                id INTEGER PRIMARY KEY, salt BYTEA NOT NULL, wrapped BYTEA NOT NULL)""")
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
    if run('SELECT count(*) FROM hpc_training WHERE rev>0').fetchone()[0]:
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


def editor(year, row):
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
            fill_year(run,year)
            save(run,year,v,status,new_date.isoformat() if new_date and completed else '',memo,ext,existing,rev)
        refresh(f'{year}년 {v} 차량을 {status} 상태로 저장했습니다.')


def manage(year,rows,cipher):
    if not setting('TRAINING_DATABASE_URL'):
        st.warning('서버 임시 저장소 사용 중입니다. 재배포·서버 초기화에 대비해 변경 후 암호화 백업을 내려받으세요.')
    with st.expander('차량 추가'):
        with st.form(f'add_{year}'):
            v=st.text_input('차량번호 뒤 4자리',max_chars=4)
            if st.form_submit_button('미이수 차량 추가'):
                with database() as run:
                    fill_year(run,year)
                    save(run,year,v.strip(),'미이수','','','',b'',None)
                refresh('차량을 추가했습니다.')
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


def projected(run,year):
    # Never create records while browsing. Merge partial years without replacing edits.
    stored={r[0]:r for r in records(run,year)}
    for (v,) in run('SELECT DISTINCT vehicle FROM hpc_training WHERE yr<?',(year,)):
        stored.setdefault(v,(v,'미이수','','','',0))
    return sorted(stored.values(),key=lambda r:(STATES.index(r[1]),r[0]))


def fill_year(run,year):
    if year>2026:
        initialize(run,[(r[0],'미이수','','') for r in projected(run,year)],year)


def wrapping_key(password,salt):
    raw=hashlib.scrypt(password.encode(),salt=salt,n=32768,r=8,p=1,dklen=32,maxmem=67108864)
    return Fernet(base64.urlsafe_b64encode(raw))


def enroll(file,pwd,confirm):
    if not file or file.size>8192:
        raise ValueError('기존 관리자키 TXT 파일을 선택하세요.')
    match=re.search(rb'(?m)^([A-Za-z0-9_-]{43}=)\s*$',file.getvalue())
    if not match:
        raise ValueError('발급된 관리자키 파일을 확인하세요.')
    key=match[1].decode()
    _,seed=unlock(key)
    if len(pwd.strip())<10 or pwd!=confirm or pwd==setting('APP_PASSWORD'):
        raise ValueError('공용 접속 암호와 다른 10자 이상의 비밀번호를 두 번 동일하게 입력하세요.')
    salt=os.urandom(16)
    wrapped=wrapping_key(pwd,salt).encrypt(key.encode())
    with database() as run:
        initialize(run,seed)
        run("""INSERT INTO hpc_training_admin VALUES (1,?,?) ON CONFLICT(id)
               DO UPDATE SET salt=excluded.salt,wrapped=excluded.wrapped""",(salt,wrapped))
    return key


def login(password):
    if time.monotonic()<st.session_state.get('rt_retry',0):
        raise ValueError('잠시 후 다시 시도하세요.')
    with database() as run:
        record=run('SELECT salt,wrapped FROM hpc_training_admin WHERE id=1').fetchone()
    if not record:
        raise ValueError('먼저 편집 비밀번호를 등록하세요.')
    try:
        return wrapping_key(password,bytes(record[0])).decrypt(bytes(record[1])).decode()
    except InvalidToken:
        st.session_state.rt_retry=time.monotonic()+3
        raise ValueError('편집 비밀번호가 일치하지 않습니다.') from None


def auth(configured,admin,first=False):
    if admin:
        if st.button('편집 종료'):
            for k in ['rt_key','rt_epoch','rt_backup']:
                st.session_state.pop(k,None)
            st.rerun()
        return
    if configured:
        with st.expander('관리자 편집'):
            st.checkbox('편집 비밀번호를 잊으셨나요?',key='rt_reset')
            with st.form('rt_edit_login',clear_on_submit=True):
                password=st.text_input('편집 비밀번호',type='password')
                if st.form_submit_button('편집 시작'):
                    st.session_state.rt_key=login(password)
                    st.session_state.rt_epoch=admin_epoch()
                    st.rerun()
    if configured and not st.session_state.get('rt_reset'):
        return
    with st.expander('편집 비밀번호 재설정' if configured else '최초 관리자 등록 · 기존 키 파일로 명단 연결',expanded=first):
        st.caption('관리자만 최초 1회 등록하세요. 기존 키를 복사할 필요 없이 발급 파일을 그대로 선택하면 됩니다.')
        with st.form('rt_enroll',clear_on_submit=True):
            file=st.file_uploader('HPC_보수교육_관리자키.txt',type=['txt'])
            password=st.text_input('새 편집 비밀번호 · 10자 이상',type='password')
            confirmation=st.text_input('새 편집 비밀번호 확인',type='password')
            if st.form_submit_button('비밀번호 등록 및 편집 시작'):
                st.session_state.rt_key=enroll(file,password,confirmation)
                st.session_state.rt_epoch=admin_epoch()
                st.rerun()


def update_grid(run,year,subset,frame):
    fill_year(run,year)
    changed=0
    for old,(_,new) in zip(subset,frame.iterrows()):
        v,status,day,note,ext,rev=old
        if new['차량번호']!=v:
            raise ValueError('목록이 바뀌었습니다. 다시 조회해 주세요.')
        if new['이수'] and new['면제']:
            raise ValueError(f'{v} 차량의 이수와 면제 중 하나만 체크하세요.')
        new_status='이수' if new['이수'] else ('면제' if new['면제'] else '미이수')
        new_day='' if pd.isna(new['이수일']) else pd.Timestamp(new['이수일']).date().isoformat()
        if new_status!='이수':
            if new_day and new_day!=day:
                raise ValueError(f'{v} 차량의 이수란을 체크하세요.')
            new_day=''
        if (status,day)==(new_status,new_day):
            continue
        if ext and new_status!='이수':
            raise ValueError(f'{v} 차량은 아래 상세 수정에서 수료증 삭제를 확인한 후 변경하세요.')
        try:
            validate(year,v,new_status,new_day,note,'',b'')
        except ValueError as e:
            raise ValueError(f'{v} 차량 · {e}') from None
        if not run("""UPDATE hpc_training SET status=?,finished=?,rev=rev+1
                      WHERE yr=? AND vehicle=? AND rev=?""",(new_status,new_day,year,v,rev)).rowcount:
            raise ValueError('다른 관리자가 수정했습니다. 새로고침 후 다시 입력해 주세요.')
        changed+=1
    return changed


def grid(year,subset,admin):
    st.caption('이수에 체크하고 이수일을 입력한 뒤 저장하세요. 두 칸을 모두 해제하면 미이수로 저장됩니다.')
    df=pd.DataFrame([{'차량번호':v,'이수':s=='이수','이수일':date.fromisoformat(d) if d else None,
                      '면제':s=='면제','수료증':'첨부됨' if ext else '—','메모':note}
                     for v,s,d,note,ext,_ in subset])
    if not admin:
        df=df.drop(columns=['메모'])
    # Give the empty January roster an explicit date type for the browser editor.
    df['이수일']=pd.to_datetime(df['이수일'])
    version=hashlib.sha256(repr((subset,bool(admin))).encode()).hexdigest()[:20]
    with st.form(f'rt_grid_{year}_{version}'):
        edited=st.data_editor(df,hide_index=True,use_container_width=True,height=465,
            disabled=['차량번호','수료증']+(['메모'] if admin else []),key=f'rt_cells_{year}_{version}',
            column_config={'이수일':st.column_config.DateColumn('이수일',format='YYYY-MM-DD',
                min_value=date(year,1,1),max_value=date(year,12,31))})
        password=edit_password(admin,'multi_'+version)
        if st.form_submit_button('이수 현황 저장',type='primary'):
            try:
                authorize_save(admin,password)
                with database() as run:
                    count=update_grid(run,year,subset,edited)
            except ValueError as error:
                st.error(str(error))
                return
            refresh(f'{year}년 차량 {count}대 변경 완료' if count else '변경 사항이 없습니다.')


def edit_password(admin,tag):
    if not admin:
        return st.text_input('관리자 편집 비밀번호',type='password',key='password_'+tag,
                             placeholder='저장할 때 입력 · 이후 편집 종료 전까지 유지')
    return None


def authorize_save(admin,password):
    if not admin:
        if not password:
            raise ValueError('저장하려면 관리자 편집 비밀번호를 입력하세요.')
        epoch=admin_epoch()
        key=login(password)
        if not epoch or epoch!=admin_epoch():
            raise ValueError('관리자 설정이 변경되었습니다. 새로고침하세요.')
        st.session_state.rt_epoch=epoch
        st.session_state.rt_key=key


def quick_edit(year,subset,admin):
    options={r[0]:r for r in subset}
    with st.container(border=True):
        st.markdown(f'#### {year}년 차량별 이수 등록')
        v=st.selectbox('차량 선택',list(options),key=f'pick_{year}',
                       format_func=lambda x:f'{x}  ·  {options[x][1]}')
        _,state,day,note,ext,rev=options[v]
        tag=f'{year}_{v}_{rev}_{bool(admin)}'
        with st.form('single_'+tag):
            a,b,c=st.columns([1,2,1])
            done=a.checkbox('이수',value=state=='이수',key='done_'+tag)
            finished=b.date_input('이수일',value=date.fromisoformat(day) if day else None,
                                  min_value=date(year,1,1),max_value=date(year,12,31),
                                  format='YYYY-MM-DD',key='finished_'+tag)
            exempt=c.checkbox('면제',value=state=='면제',key='exempt_'+tag)
            st.caption('이수에 체크하고 실제 교육일을 입력하세요. 두 체크를 모두 해제하면 미이수로 저장됩니다.')
            password=edit_password(admin,'one_'+tag)
            if st.form_submit_button(f'{v} 차량 저장',type='primary'):
                try:
                    if done and exempt:
                        raise ValueError('이수 또는 면제 중 하나만 선택하세요.')
                    if done and not finished:
                        raise ValueError('이수일을 입력하세요.')
                    if not done and finished and finished.isoformat()!=day:
                        raise ValueError('이수일을 입력하셨습니다. 이수에 체크해 주세요.')
                    target='이수' if done else ('면제' if exempt else '미이수')
                    new_day=finished.isoformat() if done else ''
                    if (state,day)==(target,new_day):
                        st.info('변경된 내용이 없습니다.')
                        return
                    authorize_save(admin,password)
                    frame=pd.DataFrame([{'차량번호':v,'이수':done,'이수일':new_day or None,'면제':exempt}])
                    with database() as run:
                        update_grid(run,year,[options[v]],frame)
                except ValueError as error:
                    st.error(str(error))
                    return
                refresh(f'{year}년 {v} 차량 · {target} {new_day} 저장 완료')


def admin_epoch():
    with database() as run:
        rec=run('SELECT salt FROM hpc_training_admin WHERE id=1').fetchone()
        return bytes(rec[0]) if rec else None


def _render(compact):
    admin=st.session_state.get('rt_key')
    if admin and (not st.session_state.get('rt_epoch') or st.session_state.rt_epoch!=admin_epoch()):
        for k in ('rt_key','rt_epoch','rt_backup'):
            st.session_state.pop(k,None)
        admin=None
    default=setting('TRAINING_KEY')
    current=today().year
    if not compact:
        st.header('운수종사자 보수교육')
        if 'rt_message' in st.session_state:
            st.success(st.session_state.pop('rt_message'))
    with database() as run:
        configured=bool(run('SELECT 1 FROM hpc_training_admin WHERE id=1').fetchone())
        if admin or default:
            cipher,seed=unlock(admin or default)
            if not run('SELECT 1 FROM hpc_training WHERE yr=2026 LIMIT 1').fetchone():
                initialize(run,seed)
        years=[r[0] for r in run('SELECT DISTINCT yr FROM hpc_training').fetchall()]
        choices=sorted(set(years)|set(range(2026,max(current+2,2028))))
        year=max(2026,current)
        if not compact:
            year=st.selectbox('조회 연도',choices,index=choices.index(year),
                              format_func=lambda y:f'{y}년',key='rt_year')
        rows=projected(run,year)
    if not rows:
        if year==2026:
            summary(year,25,0,16,0)
        else:
            summary(year,0,41,0,0)
        st.caption('운수종사자 보수교육 메뉴에서 차량 명단을 연결하세요.' if compact else '현재는 원본 집계만 표시됩니다. 아래에서 관리자키 파일과 편집 비밀번호를 등록하면 차량 선택 · 이수 체크 · 이수일 입력란이 열립니다.')
        if not compact:
            auth(configured,admin,first=True)
        return
    summary(year,sum(r[1]=='이수' for r in rows),sum(r[1]=='미이수' for r in rows),
            sum(r[1]=='면제' for r in rows),sum(bool(r[4]) for r in rows))
    if compact:
        return
    if not configured:
        auth(configured,admin,first=True)
    left,right=st.columns(2)
    q=left.text_input('차량번호 검색',placeholder='뒤 4자리',key=f'rt_search{year}').strip()
    state=right.selectbox('상태 필터',['전체',*STATES,'이수 · 수료증 없음'],key=f'rt_filter{year}')
    subset=[r for r in rows if q in r[0] and (state=='전체' or state==r[1] or
            (state=='이수 · 수료증 없음' and r[1]=='이수' and not r[4]))]
    if not subset:
        st.info('조건에 맞는 차량이 없습니다.')
    elif configured and st.radio('작업 방식',['차량별 등록','여러 대 일괄 수정'],horizontal=True,
                                  label_visibility='collapsed',key='rt_work')=='여러 대 일괄 수정':
        grid(year,subset,admin)
    else:
        if configured:
            quick_edit(year,subset,admin)
        st.markdown(f'**{year}년 차량별 현황 · {len(subset)}대**')
        st.dataframe([{'차량번호':v,'교육 상태':s,'이수일':day or '—',
                       '수료증':'첨부됨' if ext else ('—' if s=='면제' else '미첨부')}
                      for v,s,day,note,ext,_ in subset],hide_index=True,use_container_width=True,height=465)
    if configured:
        auth(configured,admin)
    if admin and subset:
        with st.expander('수료증 첨부 · 차량별 상세 수정'):
            options={r[0]:r for r in subset}
            v=st.session_state.get(f'pick_{year}')
            if v not in options:
                v=next(iter(options))
            chosen=st.selectbox('관리할 차량',list(options),index=list(options).index(v),key=f'edit{year}_{v}')
            editor(year,options[chosen])
    if admin:
        manage(year,rows,cipher)


def render_training(compact=False):
    try:
        _render(compact)
    except ValueError as e:
        st.error(str(e))
    except InvalidToken:
        st.error('백업 파일과 관리자 키가 일치하지 않습니다.')
    except Exception:
        st.error('보수교육 저장소에 연결할 수 없습니다. 관리자에게 설정 확인을 요청하세요.')
