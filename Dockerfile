# AutoPkg on Linux, with everything it needs for packages and disk images. See 'Running on Linux' in the README.
FROM debian:trixie-slim AS tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake g++ gcc git libarchive-dev libbz2-dev libjson-c-dev liblzma-dev libssl-dev make pkg-config zlib1g-dev
COPY Scripts/linux /linux
RUN /linux/build_tools.sh /tools

FROM python:3.11-slim-trixie
# mkfs.hfsplus is in non-free. AutoPkg itself does not need the second line of packages, but recipes do.
# Their processors run programs that every Mac has, tar needs bzip2 and xz, and git needs ssh for private repos.
# Some look for 7-Zip only where Homebrew puts it on an Intel Mac.
RUN sed -i "s/^Components: main$/Components: main non-free/" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
    7zip curl git hfsprogs libarchive13t64 libbz2-1.0 libjson-c5 liblzma5 libssl3t64 \
    bzip2 jq libxml2-utils openssh-client patch rsync unzip xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/bin/7z /usr/local/bin/7z
COPY requirements.txt /tmp/
# The options in it are for the macOS package, which builds everything from source.
RUN grep -v "^--" /tmp/requirements.txt > /tmp/versions.txt \
    && pip install --no-cache-dir --disable-pip-version-check -r /tmp/versions.txt
COPY --from=tools /tools/ /usr/local/bin/
COPY Code /opt/autopkg
# This is where the first line of the autopkg script expects Python.
RUN mkdir /usr/local/autopkg \
    && ln -s /usr/local/bin/python3 /usr/local/autopkg/python \
    && ln -s /opt/autopkg/autopkg /usr/local/bin/autopkg

# Preferences, recipe repos, overrides and the cache are all in the home folder.
# Anybody can write to it, so that "docker run --user" works.
RUN useradd --home-dir /home/autopkg --create-home autopkg \
    && mkdir -p /home/autopkg/.config/Autopkg \
    && echo '{}' > /home/autopkg/.config/Autopkg/config.json \
    && chown -R autopkg: /home/autopkg \
    && chmod -R a+rwX /home/autopkg
ENV HOME=/home/autopkg PYTHONDONTWRITEBYTECODE=1
USER autopkg
WORKDIR /home/autopkg
VOLUME /home/autopkg
ENTRYPOINT ["autopkg"]
CMD ["help"]
