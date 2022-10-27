
#ifndef test_ast_hpp
#define test_ast_hpp
#include "modules/ast.hpp"

bool test_ast(){
    using namespace ast;
    // tseting the cpp printing for astNodes


    location loc{0, 0, 0};
    astCppRepresention printer;
    
    numericExprNode num1(loc, 1.0);
    
    variableExprNode varx(loc, varType_t::_value_t, "x");
    variableExprNode vary(loc, varType_t::_value_t, "y");
    variableExprNode vars(loc, varType_t::_value_t, "s");
    callExprNode func(loc, varType_t::_value_t, "func");
    func.addArguments(varx);
    //callExprNode n1(loc, varType_t::_module_t, "func", var);
    
    printer.write(&func);

    returnExprNode return1(loc), return2(loc, &varx);
    // return;
    printer.write(&return1);
    // return x;
    printer.write(&return2);

    // binary op:
    binaryExprNode xpy(loc, varx, astNodeBase::eAdd, vary);
    binaryExprNode assign(loc, vars, astNodeBase::eAssign, xpy);
    // value sum = x+y;
    varDeclExprNode varDecls(loc, varType_t::_value_t, "s", &xpy);
    varDeclExprNode varDecl2(loc, varType_t::_value_t, "f", &func);
    varDeclExprNode varDeclx(loc, varType_t::_value_t, "x");
    varDeclExprNode varDecly(loc, varType_t::_value_t, "y");
    variableExprNode returnvalue = varDecls.createVaribleNode();
    returnExprNode returns(loc, &returnvalue);
    printer.write(&varDecl2);

    prototypeExprNode deffunc(loc, varType_t::_value_t, "Sum");
    deffunc.addArguments(varDeclx, varDecly);
    blockExprNode block(loc);
    //block.addArguments(varDecls);
    block.addArguments(varDecls, returns);
    deffunc.addBody(&block);
    


    printer.write(&deffunc);
    // value x; 
    
    return 0;
}

#endif