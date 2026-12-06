FROM python:3.11-alpine

# Build tools support dependencies without wheels on some architectures.
RUN apk add --no-cache gcc musl-dev linux-headers python3-dev bash tzdata

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bambu_monitor.py /app/bambu_monitor.py
COPY ams_ha_sync.py /app/ams_ha_sync.py
COPY mapping_store.py /app/mapping_store.py
COPY command_guard.py /app/command_guard.py
COPY spool_wizard.py /app/spool_wizard.py
COPY spool_display.py /app/spool_display.py
COPY error_reasons.py /app/error_reasons.py
COPY pause_reason.py /app/pause_reason.py
COPY printer_diagnostics.py /app/printer_diagnostics.py
COPY inventory_share.py /app/inventory_share.py
COPY octoeverywhere_notifications.py /app/octoeverywhere_notifications.py
COPY gadget_guard.py /app/gadget_guard.py
COPY gadget_api.py /app/gadget_api.py
COPY telegram_menu.py /app/telegram_menu.py
COPY run.sh /app/run.sh
RUN chmod a+x /app/run.sh

WORKDIR /app
CMD [ "/app/run.sh" ]
