
## Interface Protocol

### Command parser
Enable the following format of the command parser for interface protocol:
```
/parent_command.sub_command
```
That is a command can have a set of subcommands or options. Say you have a config command:
/secret
as the parent command, it will just show the help print of its subcommand.
Then we have
/secret.list
which show the list of all secret item name available.
/secret.clear <item_name>
will prompt a confirmation check then clear the item name corresponded secret if passed. No <item_name> or mismatch will raise error message.
/secret.set <item_name> <value>
will set the corresponding item to the value. Prompt a overwrite check if the item exists already.

So the implement involves two part changes. Parsing and execute the commands above should be contained inside of inteface protocol. But the confirmation check/interface involves the CLI changes. I think we need to make the calling of the command function of the protocol will return a contract value to CLI to trigger the required confirmation interface for user. What's the best way to do that?
