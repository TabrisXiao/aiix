
#ifndef DTREE_H
#define DTREE_H
#include <vector>
#include <iostream>
#include <queue>
#include <stack>

#include "dgraph/include/dgraph.hpp"
namespace dgl
{
    class node : public vertex
    {
    public:
        node() = default;
        node(uint64_t n = 0) : level(n) {}
        virtual ~node()
        {
            auto edges = getOutEdges();
            for (auto e : edges)
            {
                delete e;
            }
        }
        // link to a node, the level of the linked node will be set as this->level+1;
        // the linkTo function will create a new edge linking to the target node.
        void linkTo(node &n)
        {
            auto ed = new edge();
            ed->connect(*this, n);
            n.setLevel(level + 1);
            nextNodeIndex = 0;
        }

        // convert this pointer to the type N defined in CRTP

        // deep first walk through all the node
        template <typename callable>
        void DFWalk(callable &fn)
        {
            std::stack<node *> st;
            st.push(this);
            while (st.size())
            {
                auto n1 = st.top();
                auto child_node = n1->nextNode();
                if (child_node != nullptr)
                {
                    st.push(child_node);
                    continue;
                }
                fn(n1);
                st.pop();
            }
            return;
        }

        // get the next child node
        node *nextNode()
        {
            auto buf = getOutEdges();
            if (nextNodeIndex >= buf.size())
            {
                nextNodeIndex = 0;
                return nullptr;
            }
            return dynamic_cast<node *>(buf[nextNodeIndex++]->getReceiver());
        }

        void setLevel(uint64_t lv) { level = lv; }

        uint64_t level = 0;

    private:
        // this pointer is used internal for
        uint64_t nextNodeIndex = 0;
    };

    template <class N>
    class nodebase : node
    {
    public:
        nodebase() = default;
    };
}

#endif