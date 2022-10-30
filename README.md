# To do

## What should this lib be? 

This repo is initiated from my hobby to create a library implementing the mathematical objects and algorithms, and then develop more functioning objects or libraries based on these math. So far I have no clear picture about the repo. Instead, I'd like to describe the features of this repo and add codes satisfying these features. Hope these features will lead this repo to a solid shape. 

Features:
* Each implementation should be clear and esay to read and understand. Avoid any unnecessary complexity. 
* The advanced desgin should be used as possible as I can. It can be a good practice to use those advanced conception.
* Implement the mathematcial algorithm and reuse them as much as possible to archive as much automation as I can.
* The least dependency on other packages. 

## Todo list for dgraph:
* Alternative implementation of the function `addValue` to make it more easier to use?
* To be safe, add type check to the `flow::create` and `module::createValue` to make sure the template is really the child of the correct base class.
* Currently each module in `flow` should be run at most one time, and assuming no circling case. This assumption should be relaxed in the future. Currently related implementation:
    * `value::bReady` won't be flipped if it is 1.
    * `vertex::bExplored` is used to mark if the module is ran or not.
    * `vertex::walk` is used for the `flow::run()` implementation.