"""HPC annual driver training. Only encrypted initialization data belongs in git."""
from contextlib import contextmanager
from datetime import datetime, date
from zoneinfo import ZoneInfo
from pathlib import Path
import base64, json, os, re, sqlite3, hashlib, csv, io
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


NAMED_ROSTER = '65e7d35b603d3133743134dcc326fbb4bc068e188ab800c2107543ba3d50797b'


def driver_names(run,year):
    result={}
    for v,name in run('SELECT vehicle,name FROM hpc_drivers WHERE yr<=? ORDER BY yr',(year,)):
        result[v]=name
    return result


def set_name(run,year,v,name):
    if not re.fullmatch(r'[가-힣A-Za-z .·-]{1,40}',name) or not name.strip():
        raise ValueError('성명을 확인하세요.')
    run('''INSERT INTO hpc_drivers VALUES (?,?,?) ON CONFLICT(yr,vehicle)
           DO UPDATE SET name=excluded.name''',(year,v,name.strip()))


def import_roster(run,data,only_names=False):
    if hashlib.sha256(data).hexdigest()==NAMED_ROSTER:
        roster=list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))[1:]
        if not only_names:
            initialize(run,[(v,s,d,m) for v,n,s,d,m in roster])
        for v,name,*_ in roster:
            run('INSERT INTO hpc_drivers VALUES (2026,?,?) ON CONFLICT DO NOTHING',(v,name))
    elif only_names:
        raise ValueError('성명이 포함된 2026년 차량명단 CSV 원본을 선택하세요.')
    else:
        initialize(run,read_roster(data))


def read_roster(data):
    # Restrict the import to the original, minimized 2026 roster.
    if hashlib.sha256(data).hexdigest() != "6cd36fc2b3bc23622c4fcfb30ff7db8cff7cb63225ee5d773e2a8fafee30d475":
        raise ValueError('배포된 2026년 차량명단 CSV 원본을 선택하세요.')
    return list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))[1:]


def load_legacy_roster(run):
    # Existing cloud configurations can continue seeding without any user prompt.
    secret=setting('TRAINING_KEY')
    if secret and not run('SELECT 1 FROM hpc_training WHERE yr=2026 LIMIT 1').fetchone():
        try:
            rows=json.loads(Fernet(secret.strip().encode()).decrypt(SEED.read_bytes()))
        except (InvalidToken,ValueError,OSError,AttributeError):
            return
        initialize(run,rows)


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
            run('''CREATE TABLE IF NOT EXISTS hpc_drivers(
                yr INTEGER, vehicle TEXT, name TEXT NOT NULL, PRIMARY KEY(yr,vehicle))''')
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
    names=run('SELECT yr,vehicle,name FROM hpc_drivers').fetchall()
    return cipher.encrypt(json.dumps({'records':items,'names':names},ensure_ascii=False).encode())


def restore(run, cipher, blob):
    if run('SELECT count(*) FROM hpc_training WHERE rev>0').fetchone()[0]:
        raise ValueError('기존 수정 내역이 있어 복원을 중단했습니다. 초기 상태에서만 복원 가능합니다.')
    items=json.loads(cipher.decrypt(blob))
    if isinstance(items,dict):
        for y,v,name in items['names']:
            set_name(run,y,v,name)
        items=items['records']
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


def editor(year, row, name):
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
    completed=state=='이수'
    st.caption(f'저장된 교육 상태 · {state}   {day}')
    updated_name=st.text_input('성명',name,key='name_'+tag,max_chars=40)
    memo=st.text_input('메모',note,max_chars=150,key='memo'+tag,placeholder='면제 사유나 확인사항 등')
    file=st.file_uploader('수료증 첨부 또는 교체 · PDF / JPG / PNG · 5MB 이하',
                          type=['pdf','png','jpg','jpeg'],disabled=not completed,key='file'+tag)
    remove=bool(ext) and st.checkbox('기존 수료증 삭제',key='remove'+tag)
    if st.button('성명·수료증·메모 저장',type='primary',key='save'+tag):
        if remove:
            ext,existing='',b''
        if file and completed:
            ext=file.name.rsplit('.',1)[-1].lower()
            ext='jpg' if ext=='jpeg' else ext
            existing=file.getvalue()
        with database() as run:
            fill_year(run,year)
            save(run,year,v,state,day,memo,ext,existing,rev)
            if updated_name.strip()!=name:
                set_name(run,year,v,updated_name)
        refresh(f'{year}년 {v} 차량 정보를 저장했습니다.')


def manage(year):
    if not setting('TRAINING_DATABASE_URL'):
        st.warning('서버 임시 저장소 사용 중입니다. 재배포·서버 초기화에 대비해 변경 후 암호화 백업을 내려받으세요.')
    with st.expander('차량 추가'):
        with st.form(f'add_{year}'):
            v=st.text_input('차량번호 뒤 4자리',max_chars=4)
            name=st.text_input('승무원 성명',max_chars=40)
            if st.form_submit_button('미이수 차량 추가'):
                with database() as run:
                    fill_year(run,year)
                    save(run,year,v.strip(),'미이수','','','',b'',None)
                    if name.strip():
                        set_name(run,year,v.strip(),name)
                refresh('차량을 추가했습니다.')
    backup_panel()


def backup_panel():
    with st.expander('전체 연도 백업 및 복원'):
        st.caption('수료증도 포함됩니다. 새 백업은 홈페이지 접속 비밀번호로 자동 보호됩니다. 비밀번호 변경 전 복원 및 재백업에 유의하세요.')
        if st.button('암호화 백업 만들기'):
            with database() as run:
                salt=os.urandom(16)
                cipher=wrapping_key(setting('APP_PASSWORD'),salt)
                st.session_state.rt_backup=b'HPC2:'+salt+export_data(run,cipher)
        if 'rt_backup' in st.session_state:
            st.download_button('백업 내려받기',st.session_state.rt_backup,f'haman-{today()}.hpc')
        file=st.file_uploader('이전 백업 선택',type=['hpc'])
        if file and st.button('백업 복원'):
            with database() as run:
                blob=file.getvalue()
                if blob.startswith(b'HPC2:'):
                    cipher=wrapping_key(setting('APP_PASSWORD'),blob[5:21])
                    blob=blob[21:]
                elif setting('TRAINING_KEY'):
                    cipher=Fernet(setting('TRAINING_KEY').strip().encode())
                else:
                    raise ValueError('이전 버전 백업입니다. 기존 서버에서 새 형식으로 백업해 주세요.')
                restore(run,cipher,blob)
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


def update_grid(run,year,subset,edits):
    changes=[]
    for v,status,day,note,ext,rev in subset:
        new_status,finished=edits[v]
        new_day=finished.isoformat() if finished else ''
        if new_status!='이수':
            if new_day and new_day!=day:
                raise ValueError(f'{v} 차량 · 교육 상태에서 이수를 선택하세요.')
            new_day=''
        if (status,day)==(new_status,new_day):
            continue
        if ext and new_status!='이수':
            raise ValueError(f'{v} 차량 · 아래 수료증 관리에서 기존 수료증 삭제 후 변경하세요.')
        if new_status=='이수' and not new_day:
            raise ValueError(f'{v} 차량 · 이수일을 입력하세요.')
        try:
            validate(year,v,new_status,new_day,note,'',b'')
        except ValueError as e:
            raise ValueError(f'{v} 차량 · {e}') from None
        changes.append((new_status,new_day,year,v,rev))
    if changes:
        fill_year(run,year)
    for args in changes:
        if not run("""UPDATE hpc_training SET status=?,finished=?,rev=rev+1
                      WHERE yr=? AND vehicle=? AND rev=?""",args).rowcount:
            raise ValueError('다른 관리자가 수정했습니다. 새로고침 후 다시 입력해 주세요.')
    return len(changes)


def grid(year,subset,names):
    st.markdown(f'**{year}년 차량별 현황 · {len(subset)}대**')
    st.caption('차량 행에서 교육 상태를 선택하고 이수일을 입력하거나 달력에서 고르세요. 연도나 검색 조건을 바꾸기 전에 저장하세요.')
    version=hashlib.sha256(repr(subset).encode()).hexdigest()[:20]
    edits={}
    with st.form(f'rt_grid_{year}_{version}',enter_to_submit=False):
        widths=[1.1,1.1,1.8,2.3,1.1]
        for col,label in zip(st.columns(widths),['차량번호','성명','교육 상태','이수일','수료증']):
            col.markdown(f'**{label}**')
        with st.container(height=465,border=False):
            for v,state,day,note,ext,rev in subset:
                a,n,b,c,d=st.columns(widths,vertical_alignment='center')
                tag=f'rt_{year}_{v}_{rev}'
                a.markdown(f'**{v}**')
                n.write(names.get(v,'—'))
                selected=b.selectbox(f'{v} 교육 상태',STATES,index=STATES.index(state),
                                     key=tag+'_status',label_visibility='collapsed')
                finished=c.date_input(f'{v} 이수일',value=date.fromisoformat(day) if day else None,
                                      min_value=date(year,1,1),max_value=date(year,12,31),
                                      format='YYYY-MM-DD',key=tag+'_date',label_visibility='collapsed')
                d.caption('첨부됨' if ext else ('미첨부' if state=='이수' else '—'))
                edits[v]=(selected,finished)
        if st.form_submit_button('이수 현황 저장',type='primary',use_container_width=True):
            try:
                with database() as run:
                    count=update_grid(run,year,subset,edits)
            except ValueError as error:
                st.error(str(error))
                return
            refresh(f'{year}년 차량 {count}대 변경 완료' if count else '변경 사항이 없습니다.')


def _render(compact):
    if not st.session_state.get('authenticated'):
        return
    current=today().year
    if not compact:
        st.header('운수종사자 보수교육')
        if 'rt_message' in st.session_state:
            st.success(st.session_state.pop('rt_message'))
    with database() as run:
        load_legacy_roster(run)
        years=[r[0] for r in run('SELECT DISTINCT yr FROM hpc_training').fetchall()]
        choices=sorted(set(years)|set(range(2026,max(current+2,2028))))
        year=max(2026,current)
        if not compact:
            year=st.selectbox('조회 연도',choices,index=choices.index(year),
                              format_func=lambda y:f'{y}년',key='rt_year')
        rows=projected(run,year)
        names=driver_names(run,year) if not compact else {}
    if not rows:
        if year==2026:
            summary(year,25,0,16,0)
        else:
            summary(year,0,41,0,0)
        st.caption('2026년 엑셀 집계 기준 · 저장된 차량 명단이 없습니다.')
        if not compact:
            st.info('처음 사용한다면 성명 포함 차량명단 CSV를 한 번만 불러오세요. 기존 백업이 있다면 아래에서 복원할 수 있습니다.')
            roster=st.file_uploader('2026년 차량명단 불러오기',type=['csv'])
            if roster:
                with database() as run:
                    import_roster(run,roster.getvalue())
                refresh('차량 41대를 등록했습니다.')
            backup_panel()
        return
    summary(year,sum(r[1]=='이수' for r in rows),sum(r[1]=='미이수' for r in rows),
            sum(r[1]=='면제' for r in rows),sum(bool(r[4]) for r in rows))
    if compact:
        return
    if any(v not in names for v,*_ in rows):
        with st.expander('성명 일괄 등록 · 기존 이수 내역 유지',expanded=not names):
            st.caption('2026년 성명 포함 CSV에서 차량번호가 일치하는 승무원 이름을 추가합니다. 기존 성명과 교육 기록은 유지됩니다.')
            roster=st.file_uploader('성명 포함 차량명단',type=['csv'],key='rt_names')
            if roster and st.button('성명만 반영'):
                with database() as run:
                    import_roster(run,roster.getvalue(),only_names=True)
                refresh('승무원 성명을 반영했습니다.')
    left,right=st.columns(2)
    q=left.text_input('차량번호·성명 검색',placeholder='뒤 4자리 또는 승무원 이름',key=f'rt_search{year}').strip()
    state=right.selectbox('상태 필터',['전체',*STATES,'이수 · 수료증 없음'],key=f'rt_filter{year}')
    subset=[r for r in rows if (q in r[0] or q.casefold() in names.get(r[0],'').casefold()) and (state=='전체' or state==r[1] or
            (state=='이수 · 수료증 없음' and r[1]=='이수' and not r[4]))]
    if not subset:
        st.info('조건에 맞는 차량이 없습니다.')
    else:
        grid(year,subset,names)
    if subset:
        with st.expander('성명 · 수료증 관리 · 메모'):
            options={r[0]:r for r in subset}
            chosen=st.selectbox('관리할 차량',list(options),format_func=lambda v:v+' · '+names.get(v,'—'),key=f'edit{year}')
            editor(year,options[chosen],names.get(chosen,''))
    manage(year)


def render_training(compact=False):
    try:
        _render(compact)
    except ValueError as e:
        st.error(str(e))
    except InvalidToken:
        st.error('백업 파일이 손상되었거나 저장 당시와 홈페이지 접속 비밀번호가 다릅니다.')
    except Exception:
        st.error('보수교육 저장소에 연결할 수 없습니다. 관리자에게 설정 확인을 요청하세요.')
