## AIIX

the refactor is need for the aiix backend. The refactor is to integrate the aiix into the clean frame:
```
aiix:
-- CommunicateIO
-- Orchestrator
-- Agent Runtime
-- Storage Service
-- Memory system
-- Model Gateway
-- Tool Runtime
```

The Orchestrator is the controller of the aiix, it processes all the request from inside or outside and coordinate all other modules to finish the incoming requests. It dispatch the requests to the correct unit to process. It also manages the other unit configs, start/stop. All the outside request will be processed in this unit.

The CommunicateIO consists of a set of objects like EventBus or EventSink etc. We should integrate them into one EventBus system. All the communication bewteen the frontend and the aiix will go through this pipe. It contains a input and a output queue to receive request and send out feedbacks. The input queue is drained by the orchestrator unit to process. And all other units are using this queue to send request to the Orchestrator to resolve the competition.

Model Gateway is the unit provides functions/tools to connect to LLM for inference.

Memory system is the unit taking care of memory storage and provide tools to modification the agent memory related files. It is not fully implemented yet so we just need to keep it has clear boundary.

Storage Service takes care of storing the sessions info or loggings and it also provides adapter to handle the local file systems.

Agent Runtime is the unit to take care of how we inference with the LLM. It will need to interact with other unit though the orchestrator to process the request from orchestrator.

Tool Runtime is an unit implement the tools we provided to agent runtime. It also includes adapter to execute those tools in the runtime evironment.


Each of the unit should support the following functionality:
1. check_status(): for example: Orchestrator.check_status() should return the status of the Orchestrator. The status are two candidate: `Good`, `None`, or `Error`. The status also include a string in case if the status is `Error` then the string contains the error message. And the string is empty for `Good` and `None` status. The `None` status is only for the case that no such unit found for example no agent runtime has been initialized.
2. start()/stop(): It is a basically an initializer/destructor for each unit of aiix. We introduce this method just in case that we need to have multiple agent runtime unit to run in parallel. I think we have supported multiple agentruntime parallism already.
3. reset(): it is literally stop() and start() a unit. Just for convinence to restart a unit in need.

Based on this, I think the unit would be better implemented as a child inherited from a parent class, lets say aiixUnit, if that would make the code concise and clear.


## CLI

### Configuration Refactor

 In the config.json, we add a section called "model" for mdoel gateway. The original config looks like:
```
{
  "core": {
    "stream_activity": false,
    "agent": {
      "model": "gpt-4.1-mini",
      "credential_name": "openai_api_key",
      "agent_category": "",
      "instruction_names": ["core_identity", "reasoning_loop", "delegation_policy"],
      "user_system_prompt": "",
      "enable_session_memory": true,
      "enable_user_profile_memory": false,
      "enable_long_term_memory": false,
      "max_iterations": 8
    }
  }
}
```

We need to refactor it into the format:
```
{
  "core": {
    "stream_activity": false,
    "agent": {
      "model": "gpt-4.1-mini",
      "agent_category": "",
      "instruction_names": ["core_identity", "reasoning_loop", "delegation_policy"],
      "user_system_prompt": "",
      "enable_session_memory": true,
      "enable_user_profile_memory": false,
      "enable_long_term_memory": false,
      "max_iterations": 8
    }
    "models": [
      "gpt-4.1-mini":{
        "adapter_type": "openai",
        "credential_name": "openai_api_key"
      }
    ]
  }
}
```
So that the "models" provide a quick way for configure different type of models. The "adapter_type" represents different type of model API protocol we used for LLM API. In this case, the "models" tell the LLM that if we choose the model "gpt-4.1-mini", it will use the openai_api adapter with the "openai_api_key" to connect to the LLM. If "agent" choose to use "gpt-4.1-mini" as LLM, then it will pick up the config from "models" section to setup the model gateway. If the model name match is not found, raise an error to the output through EventBus.

### Builtin Command

The CLI parse all input initiated with "/" into a builtin command and return No such command error if no match found.

I want to add the command `/model` to show the list of model backend supports for user to choose. Basically it just show the models from the config.json above. Say if we have the config:
```
"models": [
      "gpt-4.1-mini":{
        "adapter_type": "openai",
        "credential_name": "openai_api_key"
      }
      "gpt-4.4":{
        "adapter_type": "openai",
        "credential_name": "openai_api_key"
      }
    ]
```
this command will show:
```
avaliable models:
  1. gpt-4.1-mini (current)
  2. gpt-4.4
```
so that user can input 1 or 2 to select the model. The "current" just indicate which model is used currently.
