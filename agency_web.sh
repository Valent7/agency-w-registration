#!/bin/sh
# Render launches this file once per web process. The database lease serializes
# notifications during rolling deploys, before a visitor has opened Streamlit.
set -eu
: "${PORT:?Missing PORT}"
if [ -n "${AGENCY_ORDERS_DIRECTOR_ID:-}" ] && [ -f agency_site_notify.py ]; then
    export AW_ORDER_LAUNCHER=1
    python -u agency_site_notify.py &
fi
exec streamlit run streamlit_app.py --server.address 0.0.0.0 --server.port "$PORT" --server.headless true
