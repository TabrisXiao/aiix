# To do

Todo list for dgraph:
* Add the `walk` function 
* Make the `flow` object basically functionning. 
* Make the first build for the `flow` library.
* Alternative implementation of the function `addValue` to make it more easier to use?
* To be safe, add type check to the `flow::create` and `module::createValue` to make sure the template is really the child of the correct base class.
* Currently each module in `flow` should be run at most one time, and assuming no circling case. This assumption should be relaxed in the future. Currently related implementation:
    * `value::bReady` won't be flipped if it is 1.
    * `vertex::bExplored` is used to mark if the module is ran or not.
    * `vertex::walk` is used for the `flow::run()` implementation.