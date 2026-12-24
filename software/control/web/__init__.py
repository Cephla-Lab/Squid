"""Web pages for running workflows on this microscope from a browser: one page per kind of workflow.

control.web.server serves them from inside Squid. A workflow is a folder under control.web.workflows with a page
(static files) and a small Python class behind it (control.web.server.Workflow).
"""
