
#ifndef test_ast_hpp
#define test_ast_hpp
#include "modules/ast.hpp"

bool test_ast(){
    using namespace ast;
    // tseting the print out structure:
    /*
    value func(){
        module m1;
        value v1;
        return m1;
    }
    */
    location loc{0, 0, 0};
    
    int curIndent = 0;
    numericExprNode num1(loc, 1.0);
    varDeclExprNode varDecl(loc, varType_t::_value_t, "x");
    variableExprNode var(loc, varType_t::_value_t, "x");
    callExprNode n1(loc, varType_t::_value_t, "func");
    n1.addArguments(var);
    //callExprNode n1(loc, varType_t::_module_t, "func", var);
    astCppRepresention printer;
    printer.write(&varDecl);
    printer.write(&n1);
    return 0;
}

#endif