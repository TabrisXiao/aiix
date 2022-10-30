
#ifndef test_ast_hpp
#define test_ast_hpp
#include "ast.hpp"
#include "test_setting.hpp"

bool test_ast()
{
    using namespace ast;
    // tseting the cpp printing for astNodes

    location loc{0, 0, 0};
    astCppRepresention printer;
    std::cout.clear();

    // Testing the function definition, the expected outcome:
    // value Sum(value x, value x);
    // {
    //     value s = x + y;
    //     {}
    //     return s;
    // }
    variableASTNode varx(loc, varType_t::_value_t, "x");
    variableASTNode vary(loc, varType_t::_value_t, "y");
    variableASTNode vars(loc, varType_t::_value_t, "s");
    varDeclASTNode declx(loc, varType_t::_value_t, "x");
    varDeclASTNode decly(loc, varType_t::_value_t, "x");
    binaryASTNode sumxy(loc, varx, astNodeBase::eAdd, vary);
    varDeclASTNode decls(loc, varType_t::_value_t, "s", &sumxy);
    returnASTNode returnv(loc, &vars);
    funcDeclASTNode funcDecl(loc, varType_t::_value_t, "Sum");
    blockASTNode body(loc);
    auto proto = funcDecl.getPrototype();
    funcDecl.addChild(body);
    //funcDecl.addChild(sumxy); this line should raise exception and error message. Used to test the exception macro.
    proto->addChild(declx, decly);
    blockASTNode body2(loc);
    std::cout<<"size of :" <<funcDecl.getOutEdges().size()<<std::endl;
    body.addChild(decls, body2, returnv);

    printer.write(&funcDecl);
    return 0;
}

#endif