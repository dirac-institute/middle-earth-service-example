# logship: posts this VM's Apache logs to the gadget monitor (README.md).
# Just Python's standard library on a slim base image; nothing to install.
FROM docker.io/library/python:3.13.15-slim-trixie

COPY logship.py /srv/logship.py

# -u: print straight away, so `podman logs` shows messages as they happen.
CMD ["python3", "-u", "/srv/logship.py"]
