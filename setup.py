import os
from setuptools import find_packages, setup

VERSION = "0.0.1"


def read_file(fname):
    return open(os.path.join(os.path.dirname(__file__), fname)).read()


setup(
    name="magtogoek",
    version=VERSION,
    author="JeromeJGuay,",
    author_email="jerome.guay@dfo-mpo.gc.ca",
    description="""Magtogoek is a Linux python package and command line application (CLI) for processing ocean data. At the moment, only Accoustisc Doopler Current Profiler (ADCP) data can be processed. This package is developped by the Scientific Advice, Information and Support Branch at the Fisheries and Ocean Canada Maurice-Lamontagne Institute.""",
    long_description=read_file('README.md'),
    long_description_content_type="text/markdown",
    url="https://github.com/iml-gddaiss/magtogoek",
    install_requires=[
        "numpy>=1.26",
        "pandas>=2.1.1",
        "xarray>=2023.12",
        "scipy>=1.11.2",
        "matplotlib>=3.8",
        "netCDF4>=1.6.5",
        "gsw>=3.6.17.post1",
        "pint>=0.23",
        "pint-xarray>=0.3",
        "click>=8.1",
        "tqdm>=4.66",
        "pygeodesy>=23.12",
        "gpxpy>=1.6",
        "pynmea2>=1.19",
        "cmocean>=3.1",
        "obsub>=0.2",
        "crc16>=0.1.1",
        "pyqt5>=5.15",
    ],
    extras_require={"test": ["pytest>=8"]},
    packages=find_packages(),
    package_data={"": ["*.json"], "magtogoek/tests": ["files/*.*"]},
    include_package_data=True,
    classifiers=["Programming Language :: Python :: 3"],
    python_requires=">=3.10",
    entry_points={"console_scripts": ["mtgk=magtogoek.app:magtogoek", ]},
)
