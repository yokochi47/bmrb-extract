#!/bin/bash

set -eu

source .env.template

if [ -e .env ] ; then
  source .env
fi

check_step_back() {

  if [[ "${SERVICE_LEVEL}" = "production" ]] ; then

    echo "CAVEAT: Do you really want to change the service level from 'production' to 'development'? [y/N]"

    read ans2

    case "${ans2}" in
      y*|Y*)
        ;;
      *)
        echo Aborted.
        exit 1;;
    esac

  fi

}

echo "Choose service level: [ production or development (tcp/80) or cert-devel (tcp/80, tcp+udp/433)]"

read ans

case "${ans}" in
  p*|P*)
    SERVICE_LEVEL=production
    NGINX_SERVICE_LEVEL=${SERVICE_LEVEL}
    ;;
  d*|D*)
    check_step_back
    SERVICE_LEVEL=development
    NGINX_SERVICE_LEVEL=${SERVICE_LEVEL}
    ;;
  c*|C*)
    check_step_back
    SERVICE_LEVEL=development
    NGINX_SERVICE_LEVEL=production
    ;;
  *)
    echo "Error: ${ans} is not defined."
    exit 1
    ;;

esac

set_conv_id_range() {

 if [[ "${SERVICE_DOMAIN}" = "bmrb.io" ]] ; then

    if [[ "${SERVICE_LEVEL}" = "development" ]] ; then
      CONV_ID_RANGE_BEGIN=8100001
      CONV_ID_RANGE_END=8200000
    else
      CONV_ID_RANGE_BEGIN=1000001
      CONV_ID_RANGE_END=2000000
    fi

  elif [[ "${SERVICE_DOMAIN}" = "pdbj.org" ]] ; then

    if [[ "${SERVICE_LEVEL}" = "development" ]] ; then
      CONV_ID_RANGE_BEGIN=8000001
      CONV_ID_RANGE_END=8100000
    else
      CONV_ID_RANGE_BEGIN=2000001
      CONV_ID_RANGE_END=3000000
    fi

  fi

}

# SERVICE_SUBDOMAIN is the host part of SERVICE_HOST and may differ per service
# level: UConn serves production on extract.bmrb.io and development on
# dev.extract.bmrb.io, while Osaka uses bmrb-extract for both. Both values are
# remembered in .env, so toggling the service level with ./config.sh switches the
# hostname without re-asking; each is prompted once, defaulted per site below.
set_service_subdomain() {

  if [[ "${SERVICE_DOMAIN}" = "bmrb.io" ]] ; then

    if [[ "${SERVICE_LEVEL}" = "development" ]] ; then
      SERVICE_SUBDOMAIN_DEFAULT=dev.extract
    else
      SERVICE_SUBDOMAIN_DEFAULT=extract
    fi

  else

    SERVICE_SUBDOMAIN_DEFAULT=bmrb-extract

  fi

  if [[ "${SERVICE_LEVEL}" = "development" ]] ; then

    if [[ -z "${SERVICE_SUBDOMAIN_DEVELOPMENT:-}" ]] ; then
      echo "Enter service subdomain for development [${SERVICE_SUBDOMAIN_DEFAULT}]:"
      read ans
      SERVICE_SUBDOMAIN_DEVELOPMENT=${ans:-${SERVICE_SUBDOMAIN_DEFAULT}}
    fi

    SERVICE_SUBDOMAIN=${SERVICE_SUBDOMAIN_DEVELOPMENT}

  else

    if [[ -z "${SERVICE_SUBDOMAIN_PRODUCTION:-}" ]] ; then
      echo "Enter service subdomain for production [${SERVICE_SUBDOMAIN_DEFAULT}]:"
      read ans
      SERVICE_SUBDOMAIN_PRODUCTION=${ans:-${SERVICE_SUBDOMAIN_DEFAULT}}
    fi

    SERVICE_SUBDOMAIN=${SERVICE_SUBDOMAIN_PRODUCTION}

  fi

}

echo "The current service level is \"${SERVICE_LEVEL}\"."

if [[ "${SERVICE_LEVEL}" != "${NGINX_SERVICE_LEVEL}" ]] ; then
  echo "While nginx service level is \"${NGINX_SERVICE_LEVEL}\"."
fi

if [[ -z "${SERVICE_DOMAIN}" ]] ; then

  echo "Choose service domain: [ bmrb.io or pdbj.org ]"

  read ans

  case "${ans}" in
    b*|B*)
      SERVICE_DOMAIN=bmrb.io
      SERVICE_HELP_EMAIL=help@bmrb.io
      set_conv_id_range
      TZ=US/Eastern
      ;;
    p*|P*)
      SERVICE_DOMAIN=pdbj.org
      SERVICE_HELP_EMAIL=bmrbhelp@protein.osaka-u.ac.jp
      set_conv_id_range
      TZ=Asia/Tokyo
      ;;
    *)
      echo "Error: ${ans} is not defined."
      exit 1
      ;;
  esac

elif [[ "${SERVICE_DOMAIN}" = "bmrb.io" ]] ; then
  set_conv_id_range
  TZ=US/Eastern
elif [[ "${SERVICE_DOMAIN}" = "pdbj.org" ]] ; then
  set_conv_id_range
  TZ=Asia/Tokyo
else
  CONV_ID_RANGE_BEGIN=8900001
  CONV_ID_RANGE_END=9000000
  TZ=`date +%Z`
fi

set_service_subdomain

# Cross-site data exchange: PEER_DOMAIN is the OTHER production domain (the
# processing_site whose sessions this site imports). PEER_HOST (the peer's
# reachable host/IP) is prompted once and may be left empty to keep the
# exchange flow disabled until the peer is available.
if [[ "${SERVICE_DOMAIN}" = "bmrb.io" ]] ; then
  PEER_DOMAIN=pdbj.org
elif [[ "${SERVICE_DOMAIN}" = "pdbj.org" ]] ; then
  PEER_DOMAIN=bmrb.io
else
  PEER_DOMAIN=
fi

if [[ -z "${PEER_HOST:-}" ]] ; then
  echo "Enter peer site host/IP for cross-site data exchange (leave empty to disable):"
  read PEER_HOST
fi

# PEER_SSH_USER / PEER_PSQL describe the *peer* side and so differ per site: the
# account this site logs into, and the command that account runs there to read
# the peer's 'internal' DB (the exchange SQL is piped to it on stdin). Only
# asked when the exchange is enabled; both fall back to the documented default.
if [[ -n "${PEER_HOST}" ]] ; then

  if [[ -z "${PEER_SSH_USER:-}" ]] ; then
    echo "Enter peer site SSH account for cross-site data exchange [bmrbxchg]:"
    read PEER_SSH_USER
  fi

  if [[ -z "${PEER_PSQL:-}" ]] ; then
    echo "Enter command the peer SSH account runs to read its 'internal' database [psql -d internal]:"
    read PEER_PSQL
  fi

fi

PEER_SSH_USER=${PEER_SSH_USER:-bmrbxchg}
PEER_PSQL=${PEER_PSQL:-psql -d internal}

# PEER_ADMIN_EMAIL is independent of PEER_HOST: failure alerts are addressed to
# both admins as soon as it is set, even while the exchange flow stays disabled.
# Left unvalidated on purpose -- empty is a valid answer.
if [[ -z "${PEER_ADMIN_EMAIL:-}" ]] ; then
  echo "Enter peer site administrator e-mail address for failure alerts (leave empty to disable):"
  read PEER_ADMIN_EMAIL
fi

email_regex='^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
email_list_regex='^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}([[:space:]]*,[[:space:]]*[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})*$'

if [[ -z "${SERVICE_ADMIN_EMAIL}" ]] ; then

  echo "Enter administrator e-mail address:"

  read ans

  if ! [[ "${ans}" =~ $email_regex ]] ; then
    echo "Error: ${ans} is not valid."
    exit 1
  fi

  SERVICE_ADMIN_EMAIL=$ans

fi

if [[ -z "${SERVICE_ANNOT_EMAILS}" ]] ; then

  echo "Please set list of email addresses for annotators assigned to both sites (must have access to all sessions to handle user inquiries; comma-separated):"

  read ans

  if ! [[ "${ans}" =~ $email_list_regex ]] ; then
    echo "Error: ${ans} is not valid."
    exit 1
  fi

  SERVICE_ANNOT_EMAILS=$ans

else

 if ! [[ "${SERVICE_ANNOT_EMAILS}" =~ $email_list_regex ]] ; then
    echo "Error: ${SERVICE_ANNOT_EMAILS} is not valid."
    exit 1
 fi

fi

if [[ -z "${NGINX_LOG_FORMAT}" ]] ; then

  echo "Choose nginx log format: [ default or json ]"

  read ans

  case "${ans}" in
    j*)
      NGINX_LOG_FORMAT=json
      ;;
    *)
      NGINX_LOG_FORMAT=default
      ;;
  esac

fi

if [[ -z "${POSTGRES_PASSWORD}" ]] ; then

  echo "Enter password for PostgreSQL user (${POSTGRES_USER})"

  read ans

  case "${ans}" in
    *[[:space:]]*)
      echo "Error: ${ans} contains whitespace characters (space, tab, etc.)."
      exit 1
      ;;
    *)
      POSTGRES_PASSWORD=$ans
      ;;
  esac

fi

token_regex='^[0-9A-Z]{29}$'

if [[ -z "${MAXIT_CCD_SELF_RUNNER_TOKEN}" ]] ; then


  echo "Enter GitHub Action Runner token of ${MAXIT_CCD_REPO} repo: [29 charactors string]"

  read ans

  if ! [[ "${ans}" =~ $token_regex ]] ; then
    echo "Error: ${ans} is not valid."
    exit 1
  fi

  MAXIT_CCD_SELF_RUNNER_TOKEN=$ans

fi

if [[ -z "${UTILS_NMR_SELF_RUNNER_TOKEN}" ]] ; then

  echo "Enter GitHub Action Runner token of ${UTILS_NMR_REPO} repo: [29 charactors string]"

  read ans

  if ! [[ "${ans}" =~ $token_regex ]] ; then
    echo "Error: ${ans} is not valid."
    exit 1
  fi

  UTILS_NMR_SELF_RUNNER_TOKEN=$ans

fi

if [[ -z "${AUTH_SECRET}" ]] ; then

  AUTH_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")

fi

if [[ -z "${PREFECT_API_AUTH_STRING}" ]] ; then

  PREFECT_API_AUTH_STRING="admin:$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")"

fi

# Gunicorn auto-reloads on source change in development (the backend source is
# volume-mounted), so edits take effect without restarting the container; empty
# in production. Gunicorn applies this natively via the GUNICORN_CMD_ARGS env var.
if [[ "${SERVICE_LEVEL}" = "development" ]] ; then
  GUNICORN_CMD_ARGS="--reload"
else
  GUNICORN_CMD_ARGS=""
fi

grep -v '=\s' .env.template | grep -v SERVICE_HOST > .env

cat << EOF >> .env
##
## Configure bellow lines
##
export AUTH_SECRET=${AUTH_SECRET}
export SMTP_SERVER=${SMTP_SERVER}
export CONV_ID_RANGE_BEGIN=${CONV_ID_RANGE_BEGIN}
export CONV_ID_RANGE_END=${CONV_ID_RANGE_END}
export TZ=${TZ}

# Standalone NMR data conversion service
export SERVICE_LEVEL=${SERVICE_LEVEL}
export SERVICE_DOMAIN=${SERVICE_DOMAIN}
export SERVICE_SUBDOMAIN_PRODUCTION=${SERVICE_SUBDOMAIN_PRODUCTION}
export SERVICE_SUBDOMAIN_DEVELOPMENT=${SERVICE_SUBDOMAIN_DEVELOPMENT}
export SERVICE_SUBDOMAIN=${SERVICE_SUBDOMAIN}
export SERVICE_HOST=${SERVICE_SUBDOMAIN}.${SERVICE_DOMAIN}
export SERVICE_ADMIN_EMAIL=${SERVICE_ADMIN_EMAIL}
export SERVICE_HELP_EMAIL=${SERVICE_HELP_EMAIL}
export SERVICE_ANNOT_EMAILS="${SERVICE_ANNOT_EMAILS}"

# Cross-site data exchange (peer production server; empty PEER_HOST disables it)
export PEER_HOST=${PEER_HOST}
export PEER_DOMAIN=${PEER_DOMAIN}
export PEER_ADMIN_EMAIL="${PEER_ADMIN_EMAIL}"
export PEER_SSH_USER=${PEER_SSH_USER}
export PEER_PSQL="${PEER_PSQL}"

# Nginx
NGINX_LOG_FORMAT=${NGINX_LOG_FORMAT}

# Backend (Flask)
FLASK_ENV=${SERVICE_LEVEL}
export FLASK_API_URL=http://backend:8000/api/
export GUNICORN_CMD_ARGS=${GUNICORN_CMD_ARGS}

# PostgreSQL
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
# Data volume isolated per service level (overrides .env.template defaults)
POSTGRES_DATA_VOL_LABEL=pg_data_${SERVICE_LEVEL}
POSTGRES_DATA_VOL_DIR=/var/lib/pg_data_${SERVICE_LEVEL}
export SERVICE_DATABASE_URL=postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@${POSTGRES_HOST}:5432/${POSTGRES_SERVICE_DB}
PREFECT_API_DATABASE_CONNECTION_URL=postgresql+asyncpg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@${POSTGRES_HOST}:5432/${POSTGRES_PREFECT_DB}

# Prefect API credentials: the server requires them, every client sends them.
# Never leave either one empty: Prefect reads that as "authentication on, blank
# password" and rejects its own clients.
PREFECT_SERVER_API_AUTH_STRING=${PREFECT_API_AUTH_STRING}
PREFECT_API_AUTH_STRING=${PREFECT_API_AUTH_STRING}

# GitHub Container Repository
MAXIT_CCD_SELF_RUNNER_TOKEN=${MAXIT_CCD_SELF_RUNNER_TOKEN}
UTILS_NMR_SELF_RUNNER_TOKEN=${UTILS_NMR_SELF_RUNNER_TOKEN}

EOF

check_file () {

  if [[ ! -e ${1} ]] || [[ -z ${1} ]] ; then
    echo Failed to generate ${1} file.
    exit 1
  fi

  echo Generated ${1} file.

}

check_file .env

source .env

#
# Write nginx.conf
#
( cd nginx
  rm -f nginx.conf.template
  ln -s nginx-${NGINX_SERVICE_LEVEL}.conf.template nginx.conf.template )
sed -e 's/${SERVICE_HOST}/'"${SERVICE_HOST}"'/' < nginx/nginx.conf.template | \
sed -e 's/${NGINX_LOG_FORMAT}/'"${NGINX_LOG_FORMAT}"'/' > nginx/nginx.conf

check_file nginx/nginx.conf

#
# Write ssl.conf
#
envsubst < nginx/ssl-${NGINX_SERVICE_LEVEL}.conf.template > nginx/ssl.conf

check_file nginx/ssl.conf

#
# Write init.sql
#
( cd postgres
  rm -f init.sql.template
  cat setup-service.sql.template > init.sql.template
  cat init-service.sql.template >> init.sql.template
  cat init-prefect.sql.template >> init.sql.template )
envsubst < postgres/init.sql.template > postgres/init.sql

check_file postgres/init.sql

#
# Write reset.sql (development only; used by reset_db.sh)
#
if [[ "${SERVICE_LEVEL}" = "development" ]] ; then
  ( cd postgres
    cat reset-service.sql.template > reset.sql.tmp.template
    cat init-service.sql.template >> reset.sql.tmp.template )
  envsubst < postgres/reset.sql.tmp.template > postgres/reset.sql
  rm -f postgres/reset.sql.tmp.template

  check_file postgres/reset.sql
fi

#
# Write certbot.sh
#
envsubst < certbot/certbot.sh.template > certbot/certbot.sh

check_file certbot/certbot.sh

#
# Frontend
#
# Frontend package version (shown in the footer), injected into site.config.ts.
export FRONTEND_VERSION=$(grep -m1 '"version"' frontend/package.json \
  | sed -E 's/.*"version"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/')

if [[ ${SERVICE_DOMAIN} = "bmrb.io" ]] ; then

  ( cd frontend/src
    rm -f index.html site.config.ts
    ln -s index.bmrb.html index.html
    envsubst < bmrb.config.ts.template > bmrb.config.ts
    ln -s bmrb.config.ts site.config.ts )

elif [[ "${SERVICE_DOMAIN}" = "pdbj.org" ]] ; then

  ( cd frontend/src
    rm -f index.html site.config.ts
    ln -s index.bmrbj.html index.html
    envsubst < bmrbj.config.ts.template > bmrbj.config.ts
    ln -s bmrbj.config.ts site.config.ts )

fi

check_file frontend/src/index.html
check_file frontend/src/site.config.ts

#
# Backend
#
envsubst < backend/app/core/site_config.py.template > backend/app/core/site_config.py

check_file backend/app/core/site_config.py

#
# systemd unit (installed by ./install_systemd.sh)
#
export SERVICE_DIR="${PWD}"
export SERVICE_USER="${USER}"

envsubst < systemd/bmrb-extract.service.template > systemd/bmrb-extract.service

check_file systemd/bmrb-extract.service

envsubst < systemd/bmrb-extract.sudoers.template > systemd/bmrb-extract.sudoers

check_file systemd/bmrb-extract.sudoers
