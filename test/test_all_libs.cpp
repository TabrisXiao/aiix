
#include <vector>
#include <iostream>
#include "logging/logging.hpp"
#include "testcase/test_dgraph.hpp"
#include "testcase/test_program.hpp"
#include "testcase/test_ast.hpp"
//#include "test/test_modules.hpp"

int main(){
    glogger.verbose_level = logger::eError;

    test_vertex_edge();
    test_tree();

    test_module();
    test_flow();

    test_ast();
    runtimelog()<<"All tests passed!"<<std::endl;
   //static_cast<vertex*>(&v1)->print();
}