
#include <vector>
#include <iostream>
#include "logging/logging.hpp"
#include "dgraph/include/dgraph.hpp"
#include "test/test_dgraph.hpp"
#include "test/test_program.hpp"
//#include "test/test_modules.hpp"
using namespace dgl;

int main(){
    glogger.verbose_level = logger::eTrace;

    test_vertex_edge();
    test_module();
    test_flow();
    test_tree();
    std::cout<<"All tests passed!"<<std::endl;
   //static_cast<vertex*>(&v1)->print();
}