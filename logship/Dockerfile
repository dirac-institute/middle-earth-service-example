# logship: ships this VM's Apache logs to the gadget monitor (README.md).
# Self-contained: copy this folder into a service's repo, unchanged.
FROM docker.io/timberio/vector:0.62.0-debian

COPY vector/ /etc/logship/
COPY entrypoint.sh /usr/local/bin/logship

ENTRYPOINT ["/usr/local/bin/logship"]
CMD ["run"]
