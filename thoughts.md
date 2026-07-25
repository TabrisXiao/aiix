## CLI

### role
cli should be update to adapt the new contract. The role of the cli is just parse the user input to format the contract and send to backend. And also render the backend output to human readable format and display. 

## Orchestrator

### workspace
The workspace is a local folder path orchestrator can use it to store the customized files. The orchestrator will create the workspace structure inside the given folder path:
```
workspace:
-- temp (to hold the temp files or temp scripts)
-- sessions (store the session data, include context data and the session information used to restore the session)
-- config.json (note that this file is not create by orchestrator. It is supposed to be created by user or cli. detail see the config section)
```

There should be "request.init_workspace" for the orchestrator to allow recreate the workspace in the given path. The payload should contain a folder path to contain the workspace related files/folders. 

We don't need a folder to store all the message, the message should already included in the context data and saved in the session data. 

#### Configuration
There should be a config.json file in the workspace provided to the orchestrator. It is an integrated configuration include not only the config for backend, but also may have the "cli" config. If that config.json exists, then the orchestrator can load the configuration data by the `config["core"]`. If failed to load the config from the workspace, backend should load configuration from the default_config.json.

For the core configuration: 
```
{
  "core":{
    "stream_activity": false,
    "agent"{
      "model":"gpt-4"
    }
  }
}
```


