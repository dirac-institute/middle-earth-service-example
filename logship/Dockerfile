# logship: sends this service's Apache logs to the gadget monitor.
# Self-contained: copy this folder into a service's repo and add the compose
# entry from README.md.
FROM docker.io/library/python:3.13.15-slim-trixie

COPY logship.py /srv/logship.py

# `run` unless another command is given: `podman compose run --rm logship check`.
ENTRYPOINT ["python3", "-u", "/srv/logship.py"]
CMD ["run"]
