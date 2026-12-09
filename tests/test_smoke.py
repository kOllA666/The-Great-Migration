import pmcore, pmworker

def test_packages_import_and_have_version():
    assert pmcore.__version__ == "0.1.0"
    assert pmworker.__version__ == "0.1.0"
