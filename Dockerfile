#
# HEFS-FEWS-Hub Container Image Description
#
# This container image is designed to support the exploration of HEFS ensembles using FEWS within a JupyterHub environment, as part of the CIROH-supported project.
#
# **Operating System:**
#   - Based on AlmaLinux 8.10, chosen because FEWS officially supports Red Hat-based distributions, ensuring compatibility and stability for FEWS binaries.
#
# **JupyterLab Setup:**
#   - Installs Miniconda and creates a dedicated Python environment for running JupyterLab and related Python tools.
#   - JupyterLab is configured to run as the main user interface, providing access to notebooks and Python scripts for data analysis and dashboarding.
#
# **XFCE and VNC Desktop Environment:**
#   - Installs a minimal XFCE desktop environment, providing a lightweight and user-friendly graphical interface.
#   - TurboVNC is used to enable remote desktop access, allowing users to interact with the desktop environment through their browser or a VNC client.
#   - This setup allows users to launch and interact with the FEWS standalone application in a familiar desktop environment, directly from the cloud.
#
# **Additional Features:**
#   - Includes AWS CLI for data access, Node.js for JupyterLab extensions, and other utilities (e.g., nano, Thunar file manager).
#   - FEWS binaries and panel application tools are pre-installed, with desktop shortcuts for easy access.
#
# This image is intended for use on TEEHRHub or similar JupyterHub deployments, providing a seamless environment for hydrologic model execution and analysis.

FROM almalinux:8.10
# FROM 935462133478.dkr.ecr.us-east-2.amazonaws.com/teehr:v0.4-beta

USER root
# Install EPEL repository for additional packages
RUN --mount=type=cache,target=/var/cache/dnf \
    dnf install epel-release -y

# Install Java 21 headless for the Spark driver, utilities, and individual XFCE components.
# Use the headless runtime rather than the full JDK to avoid extra desktop dependencies.
RUN --mount=type=cache,target=/var/cache/dnf \
    dnf install -y --enablerepo=epel \
    java-21-openjdk-headless \
    which \
    dpkg \
    dbus-x11 \
    xfce4-session \
    xfce4-panel \
    xfce4-settings \
    xfdesktop \
    xfwm4 \
    xfce4-terminal \
    featherpad \
    nano \
    Thunar \
    xorg-x11-server-Xorg \
    xorg-x11-xinit \
    xorg-x11-xauth \
    xorg-x11-fonts-* \
    xorg-x11-utils \
    curl \
    wget \
    git-lfs \
    perl \
    unzip && \
    dnf clean all

# Pin Spark to Java 21. pyspark prefers $JAVA_HOME over PATH, so this keeps it off any
# other JRE that lands first on PATH (e.g. FEWS's bundled, older one under /opt/fews).
ENV JAVA_HOME=/usr/lib/jvm/jre-21

    
RUN wget https://repo.almalinux.org/almalinux/8/AppStream/x86_64/os/Packages/compat-libgfortran-48-4.8.5-36.1.el8.i686.rpm &&\
    dpkg --add-architecture i386 && \
    dnf -y install compat-libgfortran-48-4.8.5-36.1.el8.i686.rpm \
    libstdc++.x86_64 \
    libstdc++.i686 \
    glibc.i686
    
ENV CONDA_ENV=notebook \
    NB_USER=jovyan \
    NB_UID=1000 \
    NB_GID=100 \
    CONDA_DIR=/opt/conda \
    SHELL=/bin/bash \
    # Add TZ configuration - https://github.com/PrefectHQ/prefect/issues/3061
    TZ=UTC

# Run conda activate each time a bash shell starts, so users don't have to manually type conda activate
# Note this is only read by shell, but not by the jupyter notebook - that relies
# on us starting the correct `python` process, which we do by adding the notebook conda environment's
# bin to PATH earlier ($NB_PYTHON_PREFIX/bin)
RUN echo ". ${CONDA_DIR}/etc/profile.d/conda.sh ; conda activate ${CONDA_ENV}" > /etc/profile.d/init_conda.sh
    
# Create jovyan user
RUN groupadd -g ${NB_GID} ${NB_USER} || true \
    && useradd -m -s /bin/bash -u ${NB_UID} -g ${NB_GID} ${NB_USER} \
    && mkdir -p /home/${NB_USER}

# ===========================================================
# Setup Python Environment
# ===========================================================

ENV PATH=${CONDA_DIR}/bin:${PATH}
RUN chown -R ${NB_USER}:${NB_GID} /opt/
# Install latest mambaforge in ${CONDA_DIR}
RUN echo "Installing Miniforge..." \
    && URL="https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-$(uname -m).sh" \
    && wget --quiet ${URL} -O installer.sh \
    && /bin/bash installer.sh -u -b -p ${CONDA_DIR} \
    && rm installer.sh \
    # && mamba install conda-lock -y \
    && ${CONDA_DIR}/bin/mamba clean -afy \
    # After installing the packages, we cleanup some unnecessary files
    # to try reduce image size - see https://jcristharif.com/conda-docker-tips.html
    # Although we explicitly do *not* delete .pyc files, as that seems to slow down startup
    # quite a bit unfortunately - see https://github.com/2i2c-org/infrastructure/issues/2047
    && find ${CONDA_DIR} -follow -type f -name '*.a' -delete


# Install Miniconda (for mamba/conda)
# RUN --mount=type=cache,target=/root/.conda/pkgs \
#     wget -q https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O /tmp/miniconda.sh \
#     && bash /tmp/miniconda.sh -b -p ${CONDA_DIR} \
#     && rm /tmp/miniconda.sh \
#     && conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main \
#     && conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r

# Create environment and install packages
RUN --mount=type=cache,target=/opt/conda/pkgs \
    ${CONDA_DIR}/bin/mamba create -n ${CONDA_ENV} -y python=3.12 \
    && ${CONDA_DIR}/bin/mamba install -n ${CONDA_ENV} -y -c conda-forge \
    websockify \
    jupyterlab \
    jupyterhub \
    awscli

# Activate conda environment by default by prepending the correct executable
ENV NB_PYTHON_PREFIX=${CONDA_DIR}/envs/${CONDA_ENV}
ENV PATH=${NB_PYTHON_PREFIX}/bin:${PATH}

# Panel Application setup
COPY dist/hefs_fews_hub-0.3.3-py3-none-any.whl hefs_fews_hub-0.3.3-py3-none-any.whl
# Install HEFS FEWS Hub
# RUN --mount=type=cache,target=/root/.cache/pip \
RUN ${NB_PYTHON_PREFIX}/bin/pip install hefs_fews_hub-0.3.3-py3-none-any.whl \
    && rm hefs_fews_hub-0.3.3-py3-none-any.whl

# Install TEEHR into the default Python and Jupyter kernel environment.
# `pip check` is compared against a pre-install baseline so that only conflicts the
# TEEHR install introduces fail the build; conflicts already present in the conda env
# (e.g. conda-forge awscli v2's tight pins) are left alone.
ARG TEEHR_VERSION=v0.8.0
RUN set -eu; \
    py="${NB_PYTHON_PREFIX}/bin/python"; \
    "$py" -m pip check | sort > /tmp/pip-check-before.txt; \
    "$py" -m pip install --no-cache-dir \
        "git+https://github.com/RTIInternational/teehr.git@${TEEHR_VERSION}"; \
    "$py" -m pip check | sort > /tmp/pip-check-after.txt; \
    new_conflicts="$(comm -13 /tmp/pip-check-before.txt /tmp/pip-check-after.txt \
        | grep -v '^No broken requirements found' || true)"; \
    rm -f /tmp/pip-check-before.txt /tmp/pip-check-after.txt; \
    if [ -n "$new_conflicts" ]; then \
        echo "TEEHR install introduced dependency conflicts:" >&2; \
        echo "$new_conflicts" >&2; \
        exit 1; \
    fi; \
    "$py" -c "import teehr"

# Smoke-test the Java/Spark runtime TEEHR depends on. `import teehr` never starts a JVM,
# so without this a broken Java setup ships and users first see JAVA_GATEWAY_EXITED.
RUN "${JAVA_HOME}/bin/java" -version \
    && SPARK_LOCAL_IP=127.0.0.1 ${NB_PYTHON_PREFIX}/bin/python -c \
    "from pyspark.sql import SparkSession; \
s = SparkSession.builder.master('local[1]').appName('build-smoke-test').getOrCreate(); \
assert s.range(3).count() == 3; \
s.stop()"

# ===========================================================
# TurboVNC (https://github.com/TurboVNC/turbovnc)
# ===========================================================
ARG TURBOVNC_VERSION=3.1
# COPY libs/turbovnc-3.1.x86_64.rpm turbovnc.rpm
RUN echo "installing TurboVNC..."
RUN wget -q "https://sourceforge.net/projects/turbovnc/files/${TURBOVNC_VERSION}/turbovnc-${TURBOVNC_VERSION}.x86_64.rpm/download" -O turbovnc.rpm \
    && dnf install -y turbovnc.rpm \
    && rm turbovnc.rpm \
    && ln -s /opt/TurboVNC/bin/* /usr/local/bin/

# Override the default xstartup script with one that works for XFCE on AlmaLinux
# RUN echo '#!/bin/sh' > ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '# Ensure DISPLAY is set (should be passed by vncserver)' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'if [ -z "$DISPLAY" ]; then' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '    export DISPLAY=:1' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'fi' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'unset SESSION_MANAGER' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'unset DBUS_SESSION_BUS_ADDRESS' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '# Give X server a moment to initialize' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'sleep 1' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo '' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && echo 'exec /usr/bin/xfce4-session' >> ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup \
#     && chmod +x ${NB_PYTHON_PREFIX}/lib/python3.12/site-packages/jupyter_remote_desktop_proxy/share/xstartup

# Setup VNC for jovyan user (jupyter-remote-desktop-proxy will use this)
RUN mkdir -p /home/${NB_USER}/.vnc \
    && echo '#!/bin/bash' > /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo 'unset SESSION_MANAGER' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo 'unset DBUS_SESSION_BUS_ADDRESS' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo 'export XDG_SESSION_TYPE=x11' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo 'export XDG_CURRENT_DESKTOP=XFCE' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo '# Start XFCE session with dbus' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && echo 'exec dbus-launch --exit-with-session startxfce4' >> /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && chmod +x /home/${NB_USER}/.vnc/xstartup.turbovnc \
    && chown -R ${NB_USER}:${NB_GID} /home/${NB_USER}/.vnc

# Disable xfce-polkit autostart if it exists (it may come as a dependency)
RUN mkdir -p /home/${NB_USER}/.config/autostart \
    && echo '[Desktop Entry]' > /home/${NB_USER}/.config/autostart/xfce-polkit.desktop \
    && echo 'Hidden=true' >> /home/${NB_USER}/.config/autostart/xfce-polkit.desktop \
    && chown -R ${NB_USER}:${NB_GID} /home/${NB_USER}/.config

# ===========================================================
# FEWS
# ===========================================================
# Copy in FEWS binaries from local directory and unzip
ARG FEWS_VERSION=fews-NA-202402-611181350-bin.zip
COPY --chown=${NB_USER}:${NB_GID} libs/fews/${FEWS_VERSION} /opt/fews/${FEWS_VERSION}

RUN mkdir -p /opt/fews \
    && chown ${NB_USER}:${NB_GID} /opt/fews \
    && su ${NB_USER} -c "unzip /opt/fews/${FEWS_VERSION} -d /opt/fews/" \
    && rm /opt/fews/${FEWS_VERSION} \
    && rm -rf /opt/fews/windows \
    && chmod +x /opt/fews/linux/jre/bin/java

# Install Node.js and npm
RUN curl -sL https://rpm.nodesource.com/setup_20.x | bash - \
    && dnf install -y nodejs \
    && npm install -g npm@7.24.0

# Copy entrypoint script for AWS configuration
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

USER ${NB_USER}
WORKDIR /home/jovyan

EXPOSE 8888
# Set entrypoint to handle AWS configuration
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]