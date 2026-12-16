#!/bin/sh
# The notebook layer for run_notebook_cell: Ubuntu's IPython kernel stack (ipykernel, jupyter_client, pyzmq)
# plus nbexec.py, which starts one kernel per kernel_id and runs a cell on it. Runs as root at build time;
# nothing is fetched at run time.
set -eu
apt-get update
apt-get install -y --no-install-recommends python3-ipykernel python3-jupyter-client
rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
chmod 0755 /opt/klass/notebook/nbexec.py
# python3-ipykernel ships the python3 kernelspec (/usr/share/jupyter/kernels/python3); make sure it is there.
[ -f /usr/share/jupyter/kernels/python3/kernel.json ] || python3 -m ipykernel install --name python3 --prefix /usr
python3 -c 'import ipykernel, jupyter_client, zmq; print("ipykernel", ipykernel.__version__, "jupyter_client", jupyter_client.__version__, "pyzmq", zmq.__version__)'
