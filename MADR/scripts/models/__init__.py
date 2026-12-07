"""Model-specific execution for the combinations other than VIC + Lohmann.

Each module holds one StationExecutor subclass (see scripts/model_executors.py)
and the code that writes that model's parameters, runs it and reads its
discharge. Nothing here knows about agents, prompts or rounds.

wrfhydro_command.py is not an executor: it is the external command through
which command.py runs WRF-Hydro, with wrfhydro_runner.py as its runner.
"""
