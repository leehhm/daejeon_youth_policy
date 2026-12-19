# 대전 청년정책 도우미 | 네이버 클라우드 서버 구축 인수인계서

**작업 목표**는 네이버 클라우드 플랫폼(NCP)에 Ubuntu VM 1대와 Cloud DB for MySQL 8.4를 만들고, 전달받은 정책으로 검색·AI 상담·답변 평가까지 동작하는지 확인하는 것입니다. 서버가 다시 켜지면 앱과 Ollama가 자동으로 시작되어야 합니다.

전달 파일은 `daejeon-policy-ncp.tar.gz`입니다. 압축을 풀면 `daejeon-policy-ncp/` 안에 이 문서, 앱 코드, 정책 CSV, 설치·점검 스크립트가 있습니다. 실제 DB 암호와 인증서는 담당자가 2~3절에서 준비합니다. 소스 폴더로 받았다면 3-1절의 B 방법을 사용합니다.

**바로가기** · [파일 전송과 DB 확인](#3-전달-파일-배치와-db-연결-확인) · [검증 결과 회신](#8-구축-완료-후-전달할-내용) · [장애 대응](#9-장애가-났을-때-확인할-순서) · [운영과 재배포](#부록-b-운영-파일과-재배포)

| 담당 범위 | 진행할 작업 | 완료 기준 |
| --- | --- | --- |
| 인프라 담당 | 1~3절 | VM에서 MySQL 인증서 검증과 로그인 성공. 앱 담당자가 VM에 접속 가능 |
| 앱 설치까지 담당 | 4~6절 | 정책 184건 저장, 161건 검색 대상 확인, AI 상담과 평가 저장 성공 |
| 외부 공개까지 요청받은 경우 | 7절 추가 | 실제 도메인의 HTTPS 주소로 접속 및 검색 성공 |
| 작업을 마칠 때 | 8절 | 해당하는 결과와 남은 작업을 기록하여 전달 |

**설치 전에 결정할 두 가지**

- 기존 AWS 상담 기록을 이어 쓸 경우 **첫 설치 전에** 부록 A의 SQLite 백업을 준비합니다. 새 상담 DB로 설치한 뒤에는 설치 스크립트가 백업으로 덮어쓰지 않습니다.
- 공개 도메인이 정해지지 않았다면 6절의 SSH 터널로 검수합니다. 도메인이 없어도 MySQL 저장과 AI 상담을 확인할 수 있습니다.

## 1. 만들 리소스와 통신 경로

```text
관리자 PC ── SSH 터널(22) ────────────────┐
외부 브라우저 ── HTTPS(443) ── Caddy(선택) ─┤
                                         ▼
                     Ubuntu VM · FastAPI 127.0.0.1:18001
                       ├─ 정책 검색 · MiniLM + FAISS + TF-IDF
                       ├─ AI 답변 · Ollama 127.0.0.1:11434
                       ├─ 상담·평가 · VM 디스크의 SQLite
                       └─ 정책 원문 · 사설망/TLS → Cloud DB for MySQL
```

**데이터 위치가 두 곳입니다.** 앱은 시작할 때 CSV 전체를 MySQL에 반영한 뒤 활성 정책을 읽어 VM 메모리에 검색 인덱스를 만듭니다. 질문, 답변, 평가와 검토한 상담 사례는 VM의 SQLite에 저장합니다. MySQL 백업만으로는 상담 기록을 복구할 수 없습니다.

### 1-1. 네트워크와 앱 VM 만들기 · NCP 콘솔

1. 사용할 리전과 VPC를 선택합니다. 새로 구성한다면 **Networking → VPC**에서 VPC 하나와 겹치지 않는 Public Subnet, Private Subnet을 준비합니다. 앱 VM과 DB를 같은 VPC에 둡니다.
2. **Compute → Server → Server 생성**에서 Ubuntu 24.04 LTS, x86-64, Public Subnet을 선택합니다. 예시 이름은 `youth-app`입니다. 소규모 검수용 출발점은 4 vCPU, RAM 16GB, 설치 전 디스크 여유 20GB 이상입니다. 부하 시험으로 확정한 운영 사양은 아닙니다.
3. 앱 전용 접근 제어 그룹(ACG)을 연결합니다. 예시 이름은 `youth-app-acg`입니다. 서버 인증키를 보관하고 공인 IP를 VM에 연결합니다. 서버 상세 화면에서 **공인 IP, 사설 IP, 적용한 ACG 이름**을 기록합니다.
4. 네이버 클라우드의 [서버 접속 안내](https://guide.ncloud-docs.com/docs/server-access-vpc)에 따라 관리자 계정을 확인합니다. 콘솔에서 관리자 비밀번호를 확인할 때 사용하는 서버 인증키와 2절의 MySQL CA 번들은 서로 다른 파일입니다.

[네트워크 구성 예시](https://guide.ncloud-docs.com/docs/vpc-procedure-vpc) · [서버 생성](https://guide.ncloud-docs.com/docs/server-create-vpc) · [공인 IP 할당](https://guide.ncloud-docs.com/docs/server-publicip-vpc)

### 1-2. 방화벽 설정 · NCP 콘솔

| 설정할 위치 | 허용할 출발지 → 목적지 | 프로토콜 / 포트 | 용도 |
| --- | --- | --- | --- |
| 앱 VM ACG 인바운드 | 관리자가 접속하는 공인 IP/32 또는 승인된 관리망 → VM | TCP 22 | SSH, 파일 전송, 터널 |
| MySQL ACG 인바운드 | 앱 VM의 ACG → MySQL | TCP 실제 DB 포트 | 정책 저장과 조회 |
| 앱 VM ACG 인바운드, 공개 시에만 | 인터넷 → VM | TCP 80, 443 | 인증서 발급, HTTPS |
| VM 내부 전용 | VM → FastAPI, Ollama | TCP 18001, 11434 | 외부 인바운드 규칙을 추가하지 않음 |

- DB에는 공인 IP나 Public 도메인이 필요 없습니다. DB 포트는 **DB 쪽 ACG**에서 앱의 접근만 허용합니다.
- 아웃바운드를 제한한다면 VM에서 DNS 조회, MySQL 사설 포트 접속, Ubuntu 패키지 저장소(HTTP/HTTPS), PyPI, PyTorch, Ollama, Hugging Face 및 각 다운로드 서버(HTTPS)로 연결할 수 있게 합니다. 별도 Network ACL과 VM 방화벽의 응답 경로도 확인합니다.
- 검색 모델은 CPU용 PyTorch로 실행합니다. Ollama는 별도 프로세스입니다. [Qwen 모델](https://ollama.com/library/qwen2.5:7b-instruct-q4_K_M) 파일만 약 4.7GB이며 첫 설치에는 검색 모델과 패키지도 내려받습니다. GPU를 사용하는 경우 드라이버와 실제 GPU 사용 여부를 별도로 확인합니다.

## 2. 정책용 Cloud DB for MySQL 8.4 만들기 · NCP 콘솔

**Database → Cloud DB for MySQL → DB Server**에서 새 DB 서버를 생성합니다. 아래 예시 값을 바꿨다면 이후 접속 설정에도 같은 값을 사용합니다.

| 콘솔 항목 | 입력하거나 확인할 값 |
| --- | --- |
| 엔진 / 데이터 로드 | MySQL 8.4 / 신규 생성 |
| VPC / Subnet | 앱 VM과 같은 VPC / DB용 Private Subnet |
| DB 서비스 이름 | 예시 `youth-policy-db`. 콘솔에서 리소스를 구분하는 이름 |
| 기본 DB 명 | `daejeon_youth`. 앱이 테이블을 만들 데이터베이스 이름 |
| DB 접속 포트 | 콘솔에서 선택한 실제 값. 기본 포트를 쓰면 `3306` |
| HOST(IP) | 접속하는 앱 VM의 **사설 IP**. 관리자 PC나 VM의 공인 IP를 넣지 않음 |
| 백업 / 고가용성 | 운영 기준에 따라 보관 기간, 백업 시각, 고가용성 여부를 선택하고 결과를 기록 |

1. 서버가 운영 중이 되면 **DB 관리 → DB User 관리**에서 앱 계정을 준비합니다. 예시 ID는 `policyapp`입니다. 해당 계정의 HOST(IP)도 VM 사설 IP로 설정합니다. 앱이 시작할 때마다 `CREATE TABLE IF NOT EXISTS`를 실행하므로 콘솔의 DDL 권한이 필요합니다. 별도 권한을 관리한다면 전용 DB에 `CREATE`, `SELECT`, `INSERT`, `UPDATE`를 허용합니다.
2. **Compute → Server → ACG**에서 MySQL 서버에 연결된 ACG를 선택하고 1-2절의 DB 인바운드 규칙을 추가합니다. 계정의 HOST(IP)와 ACG는 모두 맞아야 합니다.
3. **DB 관리 → DB Service 상세보기 → SSL/TLS 설정**에서 SSL/TLS를 활성화하고 저장합니다. 적용이 끝나면 **CA 번들 다운로드**로 `cloud-db-ca-bundle.pem`을 받습니다.
4. 쓰기 가능한 **Master 서버의 Private 도메인**을 복사합니다. 이 도메인으로 인증서를 검증합니다. `https://`, 포트, 경로를 붙이거나 임의의 별칭을 쓰지 않습니다.

[Cloud DB for MySQL 생성·계정·인증서 설정](https://guide.ncloud-docs.com/docs/database-database-5-2) · [앱 서버와 DB 사이의 ACG 설정](https://guide.ncloud-docs.com/docs/clouddbformysql-start)

## 3. 전달 파일 배치와 DB 연결 확인

### 3-1. 작업 PC에서 VM으로 전송

이 문서의 PC 명령은 Bash와 OpenSSH 기준입니다. `203.0.113.10`은 예시 주소입니다. 실제 VM 공인 IP와 로그인 계정으로 바꿉니다. **A와 B 중 하나**를 선택합니다.

**A. 압축 파일을 받은 경우** — `daejeon-policy-ncp.tar.gz`와 내려받은 `cloud-db-ca-bundle.pem`을 같은 디렉터리에 두고 그곳에서 실행합니다.

```bash
NCP_VM='root@203.0.113.10'
scp daejeon-policy-ncp.tar.gz cloud-db-ca-bundle.pem "$NCP_VM:"
ssh "$NCP_VM" 'tar -xzf daejeon-policy-ncp.tar.gz'
```

**B. 소스 폴더를 받은 경우** — `app.py`, `requirements.txt`, `deploy/ncp/`가 보이는 디렉터리에서 실행합니다. CA 번들은 그 상위 디렉터리에 둡니다. 아래 명령은 로컬 `data/`, 비밀 설정과 캐시를 제외하고 필요한 파일만 보냅니다.

```bash
NCP_VM='root@203.0.113.10'
ssh "$NCP_VM" 'mkdir -p daejeon-policy-ncp/deploy/ncp'
scp ../cloud-db-ca-bundle.pem "$NCP_VM:"
scp README.md requirements.txt app.py rag.py search_engine.py policy_store.py \
    conversation_store.py housing_eligibility.py daejeon_youth_policy_detail_all.csv \
    daejeon-youth-policy-compass-fastapi.html daejeon-youth-policy-compass-no-rag.html \
    "$NCP_VM:daejeon-policy-ncp/"
scp deploy/ncp/install.sh deploy/ncp/check.py deploy/ncp/daejeon-policy.env \
    deploy/ncp/daejeon-policy.service deploy/ncp/mysql.env.example \
    "$NCP_VM:daejeon-policy-ncp/deploy/ncp/"
```

AWS 상담 이전을 선택했다면 부록 A에 따라 백업도 별도로 전송합니다. 이제 작업 PC에서 접속합니다.

```bash
ssh "$NCP_VM"
```

### 3-2. 새 VM에서 설치 전 확인

로그인한 계정으로 전달 폴더에 들어갑니다. 명령은 Bash 기준입니다.

```bash
cd ~/daejeon-policy-ncp
```

이후 VM 명령은 root 권한 기준입니다. 일반 계정은 이 위치에서 `sudo -s`를 실행합니다. `pwd`로 **`app.py`가 있는 전달 폴더**인지 확인합니다. 터미널을 다시 열었다면 같은 방법으로 돌아옵니다.

```bash
pwd
ls -l app.py deploy/ncp/install.sh deploy/ncp/check.py ../cloud-db-ca-bundle.pem
cat /etc/os-release
uname -m
free -h
df -h /opt /var
ss -lnt
```

Ubuntu 24.04, `x86_64`, 충분한 여유 공간을 확인합니다. 기존 서비스가 18001번 포트를 사용 중이라면 먼저 충돌을 해결합니다. 11434번이 이미 열려 있다면 기존 Ollama의 설치 방식과 `ollama.service` 사용 여부를 확인합니다.

### 3-3. VM에 인증서와 접속 정보 등록

아래는 첫 설치용입니다. `mysql-client`는 연결 진단에만 사용합니다. 앱은 PyMySQL 드라이버를 사용합니다.

```bash
apt-get update
apt-get install -y mysql-client nano
install -o root -g root -m 0644 ../cloud-db-ca-bundle.pem /etc/daejeon-policy-ca.pem
if [ ! -e /etc/daejeon-policy-mysql.env ]; then
    install -o root -g root -m 0600 deploy/ncp/mysql.env.example /etc/daejeon-policy-mysql.env
fi
nano /etc/daejeon-policy-mysql.env
```

[설정 예시](deploy/ncp/mysql.env.example)의 여섯 줄을 아래 기준으로 채웁니다. `키=값` 형식이며 등호 양옆에 공백을 넣지 않습니다. nano에서 Ctrl+O, Enter로 저장하고 Ctrl+X로 나옵니다.

| 키 | 입력할 값 |
| --- | --- |
| `POLICY_MYSQL_HOST` | 2절에서 복사한 Master의 Private 도메인 |
| `POLICY_MYSQL_PORT` | DB 포트 숫자만 입력. ACG에서 허용한 포트와 일치 |
| `POLICY_MYSQL_DATABASE` | 기본 DB 명. 예시 `daejeon_youth` |
| `POLICY_MYSQL_USER` | 앱용 DB 계정. 예시 `policyapp` |
| `POLICY_MYSQL_PASSWORD` | 위 계정의 실제 DB 암호. VM의 이 파일에만 입력 |
| `POLICY_MYSQL_SSL_CA` | `/etc/daejeon-policy-ca.pem`. 따옴표 없이 절대 경로로 입력 |

**`/etc/daejeon-policy.env`는 미리 만들지 않습니다.** 설치 스크립트가 이 파일 유무로 첫 설치를 판단합니다. 미리 만들면 Qwen 모델 준비를 건너뛰고 기존 상담 백업 가져오기도 중단됩니다. MySQL 접속 파일은 systemd가 읽으므로 `source`로 실행할 필요가 없습니다.

### 3-4. VM에서 MySQL 연결 먼저 확인

아래 함수는 설정 파일에서 암호를 제외한 접속 값만 읽습니다. 비밀번호 입력창에는 DB 암호를 입력합니다. 새 터미널에서 사용하려면 함수 정의부터 다시 실행합니다.

```bash
policy_mysql() {
    local cfg=/etc/daejeon-policy-mysql.env
    mysql --protocol=TCP --connect-timeout=10 \
        --host="$(sed -n 's/^POLICY_MYSQL_HOST=//p' "$cfg")" \
        --port="$(sed -n 's/^POLICY_MYSQL_PORT=//p' "$cfg")" \
        --user="$(sed -n 's/^POLICY_MYSQL_USER=//p' "$cfg")" \
        --database="$(sed -n 's/^POLICY_MYSQL_DATABASE=//p' "$cfg")" \
        --ssl-mode=VERIFY_IDENTITY \
        --ssl-ca="$(sed -n 's/^POLICY_MYSQL_SSL_CA=//p' "$cfg")" \
        --password "$@"
}
policy_mysql --execute="SELECT DATABASE(), CURRENT_USER(); SHOW SESSION STATUS LIKE 'Ssl_cipher';"
```

**통과 기준**은 선택한 DB와 계정이 나오고 `Ssl_cipher` 값이 비어 있지 않은 것입니다. 인증서 검증이나 로그인이 실패하면 9절에서 원인을 해결한 뒤 진행합니다. 이 점검은 직접 입력한 비밀번호를 검사합니다. 앱에 저장한 비밀번호와 테이블 생성 권한은 설치 시 확인됩니다.

인프라만 담당한다면 8절의 접속·DB 결과를 앱 담당자에게 전달합니다. DB 암호와 SSH 비밀키는 결과표, 채팅이나 압축 파일에 넣지 않습니다.

## 4. 애플리케이션 설치 · 새 VM

[설치 스크립트](deploy/ncp/install.sh)는 패키지 설치, [Ollama 설치](https://docs.ollama.com/linux), 모델 다운로드, Python 가상환경 구성, 앱 복사, 전용 계정과 [systemd 서비스](deploy/ncp/daejeon-policy.service) 등록을 수행합니다. 작업 중에는 SSH 연결을 유지합니다.

**아래 두 방법 중 하나만 실행합니다.** 백업을 가져올 경우 첫 번째 명령을 먼저 실행하면 안 됩니다.

| 상황 | 전달 폴더에서 실행할 명령 |
| --- | --- |
| 새 상담 DB로 시작 | `bash deploy/ncp/install.sh` |
| 부록 A에서 준비한 AWS 상담 기록 포함 | `bash deploy/ncp/install.sh ../aws-backup.sqlite3` |

- 첫 실행 시 Ollama가 `qwen2.5:7b-instruct-q4_K_M`을 받고, 앱이 Hugging Face에서 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`를 받습니다. 설치 마지막에는 앱의 첫 응답을 약 10분까지 기다리고 웹 화면과 일반 검색을 확인합니다. 전체 설치 시간은 다운로드 속도에 따라 더 길 수 있습니다.
- 설치가 끝나면 앱은 `/opt/daejeon-policy`에서 실행됩니다. `deploy/ncp/check.py`는 전달 폴더에 있으므로 점검할 때 이 폴더를 유지합니다.
- VM에서는 `systemctl`로 실행합니다. `python app.py`만 직접 실행하면 서비스의 MySQL 환경 설정을 읽지 않아 로컬 기본값인 SQLite를 사용할 수 있습니다.

## 5. 설치 결과 검증 · 새 VM

### 서비스, 정책 저장, 모델 확인

```bash
systemctl is-enabled daejeon-policy ollama
systemctl is-active daejeon-policy ollama
journalctl -u daejeon-policy -b -n 80 --no-pager
ollama list
curl -fsS http://127.0.0.1:18001/
policy_mysql --execute="SELECT status, COUNT(*) AS policy_count FROM policies GROUP BY status;"
```

| 확인 항목 | 정상 결과 |
| --- | --- |
| 재부팅 시 시작 / 현재 상태 | 두 서비스 모두 `enabled` / `active` |
| 이번 시작 로그 | `정책 DB(mysql) 전체 184건, 활성 161건`. 직전에 `정책 CSV를 반영하지 못해` 경고가 없는지 확인 |
| 정책 테이블 | 전달된 CSV로 빈 DB에 최초 설치한 경우 `active 161`, `inactive 23`. 이후 CSV가 바뀌면 건수도 달라짐 |
| Ollama / 앱 | `ollama list`에 Qwen 모델이 표시되고 `/`는 정상 작동 메시지가 담긴 JSON 반환 |

### 일반 검색과 AI 답변 확인

```bash
python3 deploy/ncp/check.py --ai
```

[점검 스크립트](deploy/ncp/check.py)가 `/web`, `/web-no-rag` 두 화면을 열고 ‘대전 청년 월세지원’으로 `/search-no-rag`와 `/search`를 호출합니다. 네 경로 모두 `정상`이 표시되어야 합니다. `--ai`를 생략하면 Ollama 답변 검사를 건너뜁니다. 이 단계는 상담 기록을 만들지 않습니다.

**첫 상담 전에** 아래 명령으로 전체·완료·평가 기록 수를 순서대로 확인하고 적어 둡니다. 새 설치는 `0|0|0`입니다. AWS에서 이전했다면 첫 번째 숫자가 백업 당시 전체 기록 수와 일치해야 합니다.

```bash
runuser -u daejeon-policy -- sqlite3 -readonly /var/lib/daejeon-policy/conversations.sqlite3 \
    "SELECT COUNT(*), COUNT(CASE WHEN status='completed' THEN 1 END), COUNT(helpful) FROM exchanges;"
```

## 6. 브라우저에서 실제 상담과 평가 확인

**작업 PC의 새 터미널**에서 아래 주소를 VM의 실제 공인 IP와 계정으로 바꾸고 실행합니다. 아무 메시지가 없어도 연결을 유지하는 동안 터널이 동작합니다.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18001:127.0.0.1:18001 root@203.0.113.10
```

1. PC에서 [일반 검색](http://127.0.0.1:18001/web-no-rag)을 열고 ‘대전 청년 월세지원’을 입력해 정책 카드가 뜨는지 봅니다.
2. [AI 상담](http://127.0.0.1:18001/web)에서 ‘대전 청년 월세지원 신청 조건을 알려줘’처럼 개인정보 없는 질문을 한 번 보냅니다. 답변 아래 **도움이 됐어요**를 누르고 평가 저장 메시지를 확인합니다.
3. VM에서 5절의 SQLite 집계 명령을 다시 실행합니다. 다른 이용자가 없다면 전체·완료·평가 건수가 각각 1씩 증가해야 합니다. 이 단계에서만 실제 테스트 상담과 평가가 남습니다.
4. PC에서 터널을 닫을 때는 Ctrl+C를 누릅니다. 서버는 계속 실행됩니다. 로컬 포트가 이미 사용 중이면 첫 번째 `18001`과 브라우저 주소의 포트만 `18002` 등으로 바꿉니다.

`http://VM공인IP:18001`로 직접 접속하지 않습니다. FastAPI는 VM 내부에서만 수신합니다. 도메인 공개가 필요 없으면 8절로 이동합니다.

## 7. 도메인과 HTTPS 연결 · 외부 공개를 요청받은 경우만

기본 앱에는 로그인 절차가 없습니다. 공개하면 도메인에 접근할 수 있는 사람이 AI 상담을 사용할 수 있습니다. 팀 내부 검수용이면 SSH 터널을 유지하거나 조직의 접근 제어를 적용합니다.

1. DNS에서 실제 도메인의 A 레코드를 VM 공인 IP로 지정합니다. AAAA 레코드도 있다면 IPv6로 같은 서버에 도달하는지 확인합니다. 앱 VM의 TCP 80, 443을 허용합니다.
2. 기존 프록시가 있다면 해당 도메인의 **모든 경로**를 `127.0.0.1:18001`로 전달합니다. 화면이 루트 기준으로 `/chat`, `/feedback/…`, `/search-no-rag`를 호출합니다. AI 상담은 여러 번의 생성 요청을 순차 처리할 수 있어 프록시 응답 대기 시간도 확인합니다.
3. 프록시가 없는 새 VM에서는 [Caddy 공식 Ubuntu 설치 절차](https://caddyserver.com/docs/install#debian-ubuntu-raspbian)를 따릅니다. 기존 웹 서버가 80·443을 쓰고 있다면 Caddy를 추가로 설치하지 않습니다.
4. 새로 설치한 Caddy의 `/etc/caddy/Caddyfile`을 아래처럼 설정합니다. `policy.example.com`은 모든 예시에서 실제 도메인으로 바꿉니다.

```caddyfile
policy.example.com {
    redir / /web 302
    reverse_proxy 127.0.0.1:18001
}
```

```bash
caddy validate --config /etc/caddy/Caddyfile
systemctl reload caddy
journalctl -u caddy -n 30 --no-pager
```

[Caddy의 HTTPS 인증서 발급](https://caddyserver.com/docs/automatic-https)이 완료된 뒤 **작업 PC에서** `https://policy.example.com/web`을 엽니다. PC에 Python 3과 전달 폴더가 있으면 그 폴더에서 아래 명령으로 외부 경로도 확인합니다.

```bash
python3 deploy/ncp/check.py --url https://policy.example.com --ai
```

## 8. 구축 완료 후 전달할 내용

담당한 항목을 채우고, 아직 하지 않은 작업은 `미실시`로 표시합니다. 비밀번호, 인증키, 평가 토큰, 상담 원문은 결과표에서 제외합니다.

```text
[대전 청년정책 도우미 구축 결과]
작업 일시(KST) / 담당자 / 다음 담당자 =
리전·VPC / 앱 서버명 / OS·vCPU·RAM·디스크 / GPU 사용 여부 =
VM 접속 방법 / 공인·사설 IP / 허용된 관리망 =
DB 서비스명 / 버전 / 기본 DB 명 / Private 도메인·포트 =
DB 계정명 / TLS 검증 결과 / 백업 보관 기간·시간 / 고가용성 여부 =
배포한 CSV 기준일 또는 파일 해시 / MySQL 전체·활성·비활성 건수 =
앱·Ollama 자동 시작 및 실행 상태 / 사용 모델 =
일반 검색 / AI 답변 / 상담 저장 / 평가 저장 결과 =
사용자 접속 URL 또는 SSH 터널 안내 =
AWS 기록 이전 여부·이전 전후 건수 / SQLite 백업 위치·담당자 =
남은 작업 또는 장애와 마지막 오류 요약 =
```

## 9. 장애가 났을 때 확인할 순서

VM에서 다음 명령으로 앱과 Ollama의 최근 로그를 구분해 확인합니다. 서비스가 재시작되는 중이면 마지막 줄보다 먼저 발생한 오류를 찾습니다.

```bash
systemctl status daejeon-policy ollama --no-pager
journalctl -u daejeon-policy -b -n 100 --no-pager
journalctl -u ollama -b -n 50 --no-pager
```

| 증상 | 확인할 곳과 조치 |
| --- | --- |
| SSH 연결 시간이 초과됨 | VM 공인 IP 연결, 앱 ACG의 TCP 22 출발지, 현재 PC 공인 IP, Network ACL을 확인합니다. |
| `POLICY_MYSQL_…` 누락, CA 파일 오류 | 3-3절의 여섯 키와 파일 경로를 확인합니다. CA는 서비스 계정이 읽을 수 있어야 합니다. `/root`나 사용자 홈에 두면 서비스에서 접근하지 못합니다. |
| MySQL `2003`, `2005` 또는 연결 시간 초과 | VM에서 `getent hosts 실제Private도메인`으로 DNS를 확인합니다. DB 운영 상태, VPC, 양쪽 ACG와 실제 DB 포트를 확인한 뒤 3-4절을 다시 실행합니다. |
| `Access denied`, `Unknown database`, `CREATE command denied` | 계정 HOST(IP)가 VM 사설 IP인지, 계정·암호와 기본 DB 명이 맞는지, DDL 권한이 있는지 확인합니다. |
| `CERTIFICATE_VERIFY_FAILED` | [NCP 인증서 문제 해결](https://guide.ncloud-docs.com/docs/clouddbformysql-troubleshoot-common)에 따라 TLS 활성화 상태, Master Private 도메인, 내려받은 CA 번들과 VM 시각을 확인합니다. |
| 시작 중 모델 다운로드 실패 또는 프로세스 종료 | VM에서 저장소 접속과 DNS를 확인합니다. `df -h /var /opt`, `free -h`, `journalctl -k -b --grep='Out of memory'`로 디스크와 메모리를 확인합니다. |
| 일반 검색은 되지만 AI 답변이 실패함 | `curl -fsS http://127.0.0.1:11434/api/tags`와 `ollama list`로 모델명을 대조합니다. 기본 모델이 없다면 `ollama pull qwen2.5:7b-instruct-q4_K_M`을 실행합니다. |
| AI 응답이 시간 초과됨 | 모델 실행 중 `ollama ps`로 CPU/GPU 사용을 확인합니다. 앱 기본 대기 시간은 계획 단계 180초, 생성 요청당 300초입니다. `check.py --ai`의 대기 시간은 360초입니다. 프록시 제한도 별도로 확인합니다. |
| 답변은 보이지만 평가 버튼이 없거나 저장 실패 | SQLite 파일과 상위 폴더의 소유자가 `daejeon-policy`인지, 디스크 여유와 앱 로그의 `Counselor` 관련 오류를 확인합니다. |
| 업데이트 후 건수가 그대로이거나 정책이 사라짐 | 실제 설치 위치의 CSV와 최근 시작 로그를 확인합니다. 불완전한 목록을 올렸다면 검증된 전체 CSV를 복원하고 앱을 재시작합니다. |

설정을 수정했다면 `systemctl restart daejeon-policy`를 실행하고 초기화가 끝난 뒤 5절을 반복합니다. 설치가 초기에 중단되어 서비스가 아직 등록되지 않았다면 원인을 해결한 뒤 4절에서 다시 시작합니다.

## 부록 A. 기존 AWS 상담 기록 이전 · 필요한 경우만

**작업 시점은 새 VM에서 4절을 실행하기 전입니다.** 기존 상담을 옮기지 않는다면 생략합니다. 정책은 배포 CSV로 MySQL에 채우므로 이 백업은 상담과 평가를 이전할 때 사용합니다.

1. 기존 AWS 서버에서 실제 서비스가 사용하는 `POLICY_MEMORY_DB` 경로를 확인합니다. 미설정 시 `app.py` 옆 `data/conversations.sqlite3`입니다. 새 상담·평가 입력을 잠시 중지하고 진행 중인 요청이 끝날 때까지 기다립니다.
2. **기존 AWS 서버**에서 `app.py`가 있는 폴더로 이동하고 SQLite CLI로 아래 명령을 실행합니다. 기본 경로와 다르면 첫 줄의 값을 바꿉니다. 백업은 접근이 제한된 새 임시 디렉터리에 만듭니다.

```bash
old_db='data/conversations.sqlite3'
umask 077
backup_dir=$(mktemp -d /tmp/daejeon-backup.XXXXXXXX)
sqlite3 -readonly "$old_db" ".backup '$backup_dir/aws-backup.sqlite3'"
sqlite3 -readonly "$backup_dir/aws-backup.sqlite3" 'PRAGMA quick_check; SELECT COUNT(*) FROM exchanges;'
echo "$backup_dir/aws-backup.sqlite3"
```

3. `ok`와 기록 수를 확인합니다. 실행 중인 DB 본체만 복사하면 WAL에 남은 변경이 누락될 수 있습니다. 마지막 줄에 표시된 백업 파일을 작업 PC의 비공개 위치로 내려받습니다.
4. **작업 PC**에서 해당 위치로 이동한 뒤 `scp aws-backup.sqlite3 root@203.0.113.10:`으로 새 VM 로그인 계정의 홈에 전송합니다. 실제 주소로 바꿉니다. 소스 압축 파일이나 공유 폴더에는 넣지 않습니다.
5. **새 VM**의 전달 폴더에서 `ls -l ../aws-backup.sqlite3`로 확인하고 4절의 백업 포함 명령을 선택합니다. 설치 스크립트는 기존 앱 설정·상담 DB가 있거나 백업에 미반영 WAL·저널이 있으면 가져오기를 거부합니다. 이 경우 기존 파일을 삭제하지 말고 설치 진행 상태와 기록 수를 확인합니다.
6. 5절에서 기록 수가 일치하고 검색과 상담이 정상인 것을 확인한 뒤 접속 경로를 전환합니다. 백업 이후 기존 서버에 입력된 내용은 자동으로 합쳐지지 않습니다.

## 부록 B. 운영 파일과 재배포

| 경로 | 역할 |
| --- | --- |
| `/opt/daejeon-policy/` | 실행 코드, 두 HTML 화면, 정책 CSV, `.venv` |
| `/etc/daejeon-policy.env` | Ollama 모델·주소·대기 시간, 검색 캐시, SQLite 경로. [기본값](deploy/ncp/daejeon-policy.env) |
| `/etc/daejeon-policy-mysql.env` | DB 접속 정보. root 소유, 권한 `0600` |
| `/etc/daejeon-policy-ca.pem` | MySQL 검증용 CA 번들. 권한 `0644` |
| `/etc/systemd/system/daejeon-policy.service` | 실행 계정, 환경 파일, `POLICY_DB_BACKEND=mysql`, 재시작 정책 |
| `/var/cache/daejeon-policy/huggingface/` | 검색 모델 캐시 |
| `/var/lib/daejeon-policy/conversations.sqlite3` | 상담·평가 DB. VM 교체 전에 별도 백업 |
| 전달 폴더의 `deploy/ncp/check.py` | 설치 이후에도 사용하는 점검 도구 |

### 정책 CSV만 갱신할 때

[정책 저장 코드](policy_store.py)는 **전체 목록**을 기준으로 합니다. 신규 정책 몇 줄만 담은 CSV를 넣으면 빠진 공고가 모두 비활성화됩니다. `active`는 검색 대상이라는 의미이며 신청 기간이 열려 있다는 뜻은 아닙니다.

1. UTF-8 CSV에 `policy_name`, `detail_url`, `full_text`, `status`, `last_updated`, `source` 여섯 열을 모두 채웁니다. 상태는 `active` 또는 `inactive`입니다. 상세 URL이 같으면 기존 항목이 갱신되고, 새 목록에서 빠지면 `inactive`가 됩니다.
2. 이전 전체 CSV를 별도로 보관합니다. 검수한 새 전체 파일을 `/opt/daejeon-policy/daejeon_youth_policy_detail_all.csv`에 교체하고 `systemctl restart daejeon-policy`를 실행합니다. 5절에서 로그와 건수를 확인합니다.
3. 최초 적재에는 정상 CSV가 필요합니다. 기존 DB에 활성 정책이 있으면 파일 누락, 중복 URL, 필수 값 누락, 활성 0건 등 검증 실패 시 경고를 남기고 직전 DB를 사용합니다. MySQL 연결 자체가 실패하면 앱이 시작되지 않습니다.
4. 포털의 새 공고를 자동 수집하는 기능은 없습니다. DB만 직접 수정하면 재시작 시 CSV가 다시 반영됩니다. 운영 데이터 변경과 복구 모두 전체 CSV를 기준으로 진행합니다.

### 코드를 재배포하거나 VM을 교체할 때

- 새 배포본을 별도 폴더에 풀고 설치 전 기존 코드, 전체 CSV, 설정과 상담 DB를 백업합니다. 이전 배포본의 CSV가 운영본보다 오래됐다면 최신 전체 CSV를 새 배포 폴더에 먼저 반영합니다.
- 같은 VM에서는 접속 파일을 유지하고 새 전달 폴더에서 `bash deploy/ncp/install.sh`를 실행합니다. 코드·CSV·서비스 정의가 교체되고 기존 환경 파일과 상담 DB는 유지됩니다. 모델명을 변경한 경우 해당 모델을 직접 내려받아야 합니다.
- 앱 변경을 되돌릴 때는 직전 배포본과 올바른 전체 CSV를 함께 준비하고 백업 인자 없이 재설치한 뒤 5~6절을 확인합니다. MySQL 백업과 SQLite 백업은 별도로 관리합니다.
- VM을 교체하면 새 VM 사설 IP와 ACG로 DB 접근 설정을 갱신합니다. 기존 VM의 상담 DB는 부록 A의 방식으로 백업해 첫 설치 시 가져옵니다. DB도 새로 복원했다면 Private 도메인과 TLS 활성화 상태를 다시 확인합니다.
